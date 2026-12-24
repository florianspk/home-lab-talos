#!/usr/bin/env bash
# Apply prod avec upgrade Talos en rolling, nœud par nœud, arrêt au premier échec.
#
# Usage : talos_rolling_apply.sh plan.tfplan
#
# Pourquoi pas un simple `terraform apply -parallelism=1` : les talos_machine ne dépendent pas les uns
# des autres, donc quand le drain d'un worker échoue (PDB du primaire CNPG, timeout) Terraform passe
# quand même au suivant ; le provider laisse le nœud en échec cordonné, et chaque échec en cordonne un
# de plus jusqu'à ce que tout s'entasse sur le dernier worker.
#
# Ici, pour chaque talos_machine dont l'image change (= upgrade OS + reboot), dans l'ordre c0 puis w0..wN :
#   1. contrôle de santé (tous les nœuds Ready et schedulables, clusters CNPG sains, aucune ressource
#      LINSTOR hors UpToDate/Diskless) avec attente, sinon échec ;
#   2. worker : switchover des primaires CNPG hébergés sur le nœud vers un réplica sain d'un autre nœud ;
#   3. plan + apply ciblés sur ce seul talos_machine ;
#   4. au moindre échec : arrêt, le nœud reste en l'état (cordonné), aucun autre nœud n'est touché.
# Puis apply complet du reste (talos_cluster / upgrade-k8s, changements de config, helm...).
# Sans upgrade OS dans le plan, le plan validé est appliqué tel quel.
#
# Repo public : la sortie Terraform est filtrée (lignes de progression et titres d'erreur seulement),
# les logs n'affichent que des noms de nœuds et des compteurs.
set -euo pipefail

PLAN=${1:?usage: $0 plan.tfplan}
TFVARS=conf/production.tfvars
HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-1800}        # attente max d'un cluster sain avant/après un nœud (s)
SWITCHOVER_TIMEOUT=${SWITCHOVER_TIMEOUT:-600} # attente max d'un switchover CNPG (s)
POLL=${POLL:-15}
CNPG_HEALTHY="Cluster in healthy state"

WORK=$(mktemp -d "${RUNNER_TEMP:-/tmp}/rolling.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
export KUBECONFIG="$WORK/kubeconfig"

err() { echo "::error::$*"; }

# Progression uniquement : adresses de ressources et titres d'erreur, jamais d'attributs ni de valeurs
tf_filter() {
  grep --line-buffered -E \
    '^(Plan:|Apply complete|No changes)|^[^ ]+: (Modifying|Modifications complete|Still modifying|Creating|Creation complete|Still creating|Destroying|Destruction complete)|Error: ' \
    | sed -E 's/ \[id=[^]]*\]//' || true
}

tf_apply() { # tf_apply <planfile>
  terraform apply -input=false -lock-timeout=15m "$1" 2>&1 | tf_filter
}

plan_has_delete() { # plan_has_delete <planfile>
  terraform show -json "$1" | jq -e '[.resource_changes[]? | select(.change.actions | index("delete"))] | length > 0' > /dev/null
}

node_of() { # talos_machine.controller[0] -> c0, talos_machine.worker[2] -> w2 (cf. locals de talos.tf)
  local addr=$1 idx=${1##*[}
  idx=${idx%]}
  case $addr in
    talos_machine.controller\[*) echo "c$idx" ;;
    talos_machine.worker\[*) echo "w$idx" ;;
    *) return 1 ;;
  esac
}

# --- Santé du cluster -------------------------------------------------------------------------------

# Affiche la raison si le cluster n'est pas sain, rien sinon
health_problems() {
  local nodes cnpg linstor
  if ! nodes=$(kubectl get nodes -o json 2>/dev/null); then echo "API Kubernetes injoignable"; return; fi
  jq -r '.items[]
    | select((.status.conditions[] | select(.type == "Ready") | .status) != "True" or (.spec.unschedulable // false))
    | "nœud \(.metadata.name) : \(if (.spec.unschedulable // false) then "cordonné" else "NotReady" end)"' <<< "$nodes"

  if kubectl get crd clusters.postgresql.cnpg.io > /dev/null 2>&1; then
    if ! cnpg=$(kubectl get clusters.postgresql.cnpg.io -A -o json 2>/dev/null); then echo "CNPG : lecture impossible"; return; fi
    jq -r '[.items[] | select(.status.phase != "'"$CNPG_HEALTHY"'" or (.status.readyInstances // 0) < .spec.instances)] | length
      | select(. > 0) | "CNPG : \(.) cluster(s) pas sain(s)"' <<< "$cnpg"
  fi

  if kubectl -n piraeus-datastore get deploy linstor-controller > /dev/null 2>&1; then
    if ! linstor=$(kubectl -n piraeus-datastore exec deploy/linstor-controller -- linstor -m --output-version v1 resource list 2>/dev/null); then
      echo "LINSTOR : controller injoignable"; return
    fi
    jq -r '[.[][] | .volumes[]? | .state.disk_state // "?" | select(. != "UpToDate" and . != "Diskless" and . != "TieBreaker")] | length
      | select(. > 0) | "LINSTOR : \(.) volume(s) pas UpToDate (resync en cours ?)"' <<< "$linstor"
  fi
}

wait_healthy() { # wait_healthy <contexte>
  local ctx=$1 deadline=$((SECONDS + HEALTH_TIMEOUT)) problems last=""
  while true; do
    problems=$(health_problems)
    if [ -z "$problems" ]; then echo "cluster sain ($ctx)"; return 0; fi
    if [ "$problems" != "$last" ]; then echo "attente ($ctx) :"; sed 's/^/  - /' <<< "$problems"; last=$problems; fi
    if [ $SECONDS -ge $deadline ]; then
      err "cluster pas sain après ${HEALTH_TIMEOUT}s ($ctx) : $(tr '\n' ';' <<< "$problems")"
      return 1
    fi
    sleep "$POLL"
  done
}

# --- Switchover CNPG ---------------------------------------------------------------------------------

# Bascule chaque primaire CNPG hébergé sur <nœud> vers un réplica Ready d'un autre nœud
# (équivalent de `kubectl cnpg promote`, sans le plugin : patch de status.targetPrimary)
cnpg_evacuate() { # cnpg_evacuate <nœud>
  local node=$1 ns cluster replica deadline cur phase
  kubectl get crd clusters.postgresql.cnpg.io > /dev/null 2>&1 || return 0
  while read -r ns cluster; do
    [ -n "$cluster" ] || continue
    # < /dev/null : kubectl ne doit pas consommer la liste lue par la boucle
    replica=$(kubectl -n "$ns" get pods -l "cnpg.io/cluster=$cluster,cnpg.io/instanceRole=replica" -o json < /dev/null \
      | jq -r --arg node "$node" '[.items[]
          | select(.spec.nodeName != $node)
          | select(any(.status.conditions[]?; .type == "Ready" and .status == "True"))
          | .metadata.name][0] // empty')
    if [ -z "$replica" ]; then
      err "primaire CNPG sur $node sans réplica Ready ailleurs : switchover impossible, drain bloqué par le PDB"
      return 1
    fi
    echo "switchover CNPG : primaire sur $node -> réplica d'un autre nœud"
    kubectl -n "$ns" patch clusters.postgresql.cnpg.io "$cluster" --subresource=status --type=merge -p "$(jq -nc \
      --arg r "$replica" --arg ts "$(date -u +%Y-%m-%dT%H:%M:%S.%6NZ)" \
      '{status: {targetPrimary: $r, targetPrimaryTimestamp: $ts, phase: "Switchover in progress", phaseReason: "Switching over to \($r)"}}')" < /dev/null > /dev/null
    deadline=$((SECONDS + SWITCHOVER_TIMEOUT))
    while true; do
      read -r cur phase < <(kubectl -n "$ns" get clusters.postgresql.cnpg.io "$cluster" -o json < /dev/null \
        | jq -r '"\(.status.currentPrimary) \(.status.phase)"')
      if [ "$cur" = "$replica" ] && [ "$phase" = "$CNPG_HEALTHY" ]; then echo "switchover terminé"; break; fi
      if [ $SECONDS -ge $deadline ]; then err "switchover CNPG pas terminé après ${SWITCHOVER_TIMEOUT}s (nœud $node)"; return 1; fi
      sleep "$POLL"
    done
  done < <(kubectl get pods -A -l cnpg.io/instanceRole=primary --field-selector "spec.nodeName=$node" -o json \
             | jq -r '.items[] | "\(.metadata.namespace) \(.metadata.labels["cnpg.io/cluster"])"')
}

# --- Main --------------------------------------------------------------------------------------------

# talos_machine dont l'image change (upgrade OS), contrôleurs puis workers, par index
mapfile -t MACHINES < <(terraform show -json "$PLAN" | jq -r '
  .resource_changes[]?
  | select(.type == "talos_machine" and (.change.actions | index("update")))
  | select(.change.before.image != .change.after.image)
  | .address' | sort -V)

if [ ${#MACHINES[@]} -eq 0 ]; then
  echo "pas d'upgrade OS : apply du plan validé"
  tf_apply "$PLAN" || { err "terraform apply a échoué (titre de l'erreur ci-dessus, détail en local)"; exit 1; }
  exit 0
fi

(umask 077; terraform output -raw kubeconfig > "$KUBECONFIG")
echo "upgrade OS en rolling : $(for m in "${MACHINES[@]}"; do node_of "$m"; done | tr '\n' ' ')"

for m in "${MACHINES[@]}"; do
  node=$(node_of "$m")
  echo "::group::$node"
  wait_healthy "avant $node" || exit 1
  if [[ $node == w* ]]; then cnpg_evacuate "$node" || exit 1; fi

  terraform plan -input=false -lock-timeout=15m -var-file="$TFVARS" -target="$m" -out="$WORK/node.tfplan" > /dev/null 2>&1 \
    || { err "plan ciblé $node a échoué (détail en local)"; exit 1; }
  if plan_has_delete "$WORK/node.tfplan"; then err "plan ciblé $node détruit/remplace des ressources : refus"; exit 1; fi

  if ! tf_apply "$WORK/node.tfplan"; then
    err "upgrade de $node a échoué : arrêt, $node laissé en l'état (cordonné ?), les autres nœuds ne sont pas touchés"
    exit 1
  fi
  wait_healthy "après $node" || exit 1
  echo "::endgroup::"
done

echo "::group::reste du plan"
terraform plan -input=false -lock-timeout=15m -var-file="$TFVARS" -out="$WORK/rest.tfplan" > /dev/null 2>&1 \
  || { err "plan final a échoué (détail en local)"; exit 1; }
if plan_has_delete "$WORK/rest.tfplan"; then err "plan final détruit/remplace des ressources : refus"; exit 1; fi
if terraform show -json "$WORK/rest.tfplan" | jq -e '[.resource_changes[]? | select(.type == "talos_machine"
     and (.change.actions | index("update")) and .change.before.image != .change.after.image)] | length > 0' > /dev/null; then
  err "un upgrade OS reste dans le plan après le rolling : refus"; exit 1
fi
tf_apply "$WORK/rest.tfplan" || { err "terraform apply final a échoué (détail en local)"; exit 1; }
echo "::endgroup::"
echo "apply OK"
