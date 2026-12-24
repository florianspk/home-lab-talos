#!/usr/bin/env python3
"""Résumé d'un plan Terraform SANS aucune valeur (repo public : les logs et commentaires sont visibles).

Usage : terraform show -json plan.tfplan | tf_plan_summary.py summary.md
Écrit le markdown dans summary.md et dans $GITHUB_OUTPUT :
  fingerprint  hash des (adresse, actions) : l'apply refuse si son plan diffère de celui validé
  changes      nombre de ressources modifiées
  destroy      true si une ressource est détruite ou remplacée
  k8s_to       version Kubernetes cible si talos_cluster change kubernetes_version, sinon vide
  talos_to     version Talos cible si l'image d'un talos_machine change, sinon vide
  talos_images images cibles distinctes des talos_machine qui changent d'image (séparées par des espaces)
"""
import difflib
import hashlib
import json
import os
import re
import sys

plan = json.load(sys.stdin)
out_md = sys.argv[1]

rows, fp, destroy = [], [], False
k8s_to = talos_to = ""
talos_images = set()

for rc in plan.get("resource_changes", []):
    actions = rc["change"]["actions"]
    if actions in (["no-op"], ["read"]):
        continue
    addr = rc["address"]
    fp.append(rc)
    if "delete" in actions:
        destroy = True

    before = rc["change"].get("before") or {}
    after = rc["change"].get("after") or {}
    unknown = rc["change"].get("after_unknown") or {}
    # Noms d'attributs uniquement, jamais les valeurs
    attrs = sorted(k for k in set(before) | set(after) | set(unknown)
                   if before.get(k) != after.get(k) or unknown.get(k) is True)

    if rc["type"] == "talos_cluster" and before.get("kubernetes_version") != after.get("kubernetes_version"):
        k8s_to = str(after.get("kubernetes_version") or "").lstrip("v")
    if rc["type"] == "talos_machine" and before.get("image") != after.get("image"):
        m = re.search(r":v([0-9][^@]*)$", str(after.get("image") or ""))
        talos_to = m.group(1) if m else "?"
        talos_images.add(str(after.get("image") or ""))

    rows.append((addr, "/".join(actions), ", ".join(f"`{a}`" for a in attrs[:8]) + (" …" if len(attrs) > 8 else "")))

fingerprint = hashlib.sha256(json.dumps(
    {
        "resource_changes": sorted(fp, key=lambda rc: rc["address"]),
        "output_changes": plan.get("output_changes", {}),
    },
    sort_keys=True,
    separators=(",", ":"),
).encode()).hexdigest()[:16]

# ---------------------------------------------------------------------------
# Détail +/- (lignes de diff) SANS secrets
#  - attributs non sensibles : valeurs affichées sauf nom suspect (token, key, cert...) ou valeur
#    qui ressemble à un secret (PEM, base64/hex long, JWT)
#  - attributs sensibles (ex. machine_configuration) et manifests YAML : seuls les chemins des clés
#    qui changent sont listés ; la valeur n'est montrée que pour une liste blanche de clés (image, version...)
#  - ressources à secrets (talos_machine_secrets, kubeconfig...) : jamais de valeurs
# ---------------------------------------------------------------------------
try:
    import yaml
except ImportError:  # pas de PyYAML : les blocs YAML ne sont résumés qu'en nombre de lignes
    yaml = None

SECRET_TYPES = re.compile(r"^(talos_machine_secrets|talos_cluster_kubeconfig|talos_client_configuration|tls_|random_password|kubernetes_secret)")
SECRET_PATH = re.compile(r"(secret|token|passw|private|credential|kubeconfig|talosconfig|client_configuration|"
                         r"(^|[._\[])(key|keys|cert|certs|crt|ca|cas|acceptedcas|aggregatorca|id)([._\]]|$)|"
                         r"_key|key_|encryption|bootstrap)", re.I)
SAFE_LEAF = re.compile(r"^(image|version|tag|repository|chart|replicas|hostname|nameservers|servers|enabled|disabled|"
                       r"port|kind|apiversion|namespace|name|interface|vip|ip|cidr|addresses|gateway|network|"
                       r"cores|sockets|memory|dedicated|size|datastore_id|node_name|vm_id|started|on_boot|tags|"
                       r"description|labels|wait_timer|kubernetes_version|talos_version|count|mode)$", re.I)
SECRET_VALUE = re.compile(r"-----BEGIN|^[A-Za-z0-9+/=_-]{40,}$|^eyJ[A-Za-z0-9_-]+\.|^[0-9a-f]{40,}$")
HEX64 = re.compile(r"\b([0-9a-f]{8})[0-9a-f]{56}\b")
MAX_LINES_RES, MAX_LINES_TOTAL = 40, 400


def _seg(k):
    return f"[{k}]" if isinstance(k, int) else (k if re.match(r"^[\w-]+$", str(k)) else f'["{k}"]')


def _join(path, k):
    s = _seg(k)
    return path + s if s.startswith("[") or not path else f"{path}.{s}"


def _flatten(v, path="", out=None):
    """Aplati en {chemin: scalaire}. Listes de dicts avec 'name' : indexées par nom (diffs lisibles)."""
    out = {} if out is None else out
    if isinstance(v, dict):
        if not v:
            out[path] = {}
        for k, x in v.items():
            _flatten(x, _join(path, k), out)
    elif isinstance(v, list):
        if not v:
            out[path] = []
        named = all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in v)
        for i, x in enumerate(v):
            _flatten(x, f'{path}[{x["name"]}]' if named else _join(path, i), out)
    else:
        out[path] = v
    return out


def _sens(tree, path_keys):
    """True si le chemin est marqué sensible dans before_sensitive / after_sensitive."""
    t = tree
    for k in path_keys:
        if t is True:
            return True
        if isinstance(t, dict):
            t = t.get(k)
        elif isinstance(t, list) and isinstance(k, int) and k < len(t):
            t = t[k]
        else:
            return False
    return t is True


def _fmt(v, safe):
    if not safe:
        return "(masqué)"
    if isinstance(v, str):
        if SECRET_VALUE.search(v.strip()) or "\n" in v:
            return "(masqué)"
        v = HEX64.sub(r"\1…", v)
        return json.dumps(v if len(v) <= 120 else v[:117] + "…", ensure_ascii=False)
    return json.dumps(v, ensure_ascii=False)


def _value_safe(path, strict):
    if SECRET_PATH.search(path):
        return False
    if strict:  # contenu sensible : liste blanche sur la dernière clé
        leaf = re.split(r"[.\[]", path.rstrip("]"))[-1].strip('"')
        return bool(SAFE_LEAF.match(leaf))
    return True


def _yaml_docs(s):
    if s == "":
        return {}
    if yaml is None or not isinstance(s, str) or "\n" not in s:
        return None
    try:
        docs = [d for d in yaml.safe_load_all(s) if d is not None]
    except Exception:
        return None
    if not docs or not all(isinstance(d, (dict, list)) for d in docs):
        return None
    keyed = {}
    for i, d in enumerate(docs):
        if isinstance(d, dict) and "kind" in d:
            md_ = d.get("metadata") or {}
            k = "/".join(str(x) for x in (d.get("kind"), md_.get("namespace"), md_.get("name") or d.get("name")) if x)
        else:
            k = f"doc{i}"
        keyed[k] = d
    return keyed


def _diff_scalars(b, a, prefix, strict, indent, out):
    fb, fa = _flatten(b), _flatten(a)
    for p in sorted(set(fb) | set(fa)):
        vb, va = fb.get(p, None), fa.get(p, None)
        if p in fb and p in fa and vb == va:
            continue
        full = _join(prefix, p) if prefix and p else (prefix or p)
        safe = _value_safe(full, strict)
        texts = [x for x in (vb, va) if x is not None]
        if all(isinstance(x, str) for x in texts) and any("\n" in x for x in texts):
            _diff_text(vb or "", va or "", full, True, indent, out)
            continue
        if p in fb:
            out.append(f"-{indent}{full} = {_fmt(vb, safe)}")
        if p in fa:
            out.append(f"+{indent}{full} = {_fmt(va, safe)}")


def _diff_text(b, a, name, strict, indent, out):
    """Texte multi-lignes : diff structuré si YAML (machine config, manifests), sinon nombre de lignes."""
    db, da = _yaml_docs(b or ""), _yaml_docs(a or "")
    if db is not None and da is not None:
        for k in sorted(set(db) | set(da)):
            if db.get(k) == da.get(k):
                continue
            is_secret = k.lower().startswith("secret/")
            label = " › ".join(x for x in (name, k if len(set(db) | set(da)) > 1 or not k.startswith("doc") else "") if x)
            if k not in db:
                out.append(f"+{indent}{label} (nouvel objet)")
            elif k not in da:
                out.append(f"-{indent}{label} (objet supprimé)")
            elif is_secret:
                out.append(f"!{indent}{label} (Secret modifié, contenu masqué)")
            else:
                if label:
                    out.append(f"!{indent}{label}")
                _diff_scalars(db[k], da[k], "", strict, indent + ("  " if label else ""), out)
        return
    lb, la = (b or "").splitlines(), (a or "").splitlines()
    sm = difflib.SequenceMatcher(None, lb, la)
    rem = sum(i2 - i1 for op, i1, i2, _, _ in sm.get_opcodes() if op in ("replace", "delete"))
    add = sum(j2 - j1 for op, _, _, j1, j2 in sm.get_opcodes() if op in ("replace", "insert"))
    out.append(f"!{indent}{name or 'contenu'} : texte masqué, -{rem}/+{add} lignes")


def resource_diff(rc):
    ch = rc["change"]
    before, after = ch.get("before") or {}, ch.get("after") or {}
    unknown = ch.get("after_unknown") or {}
    bs, as_ = ch.get("before_sensitive") or {}, ch.get("after_sensitive") or {}
    out = []
    if SECRET_TYPES.match(rc["type"]):
        return ["!  (ressource à secrets : valeurs jamais affichées)"]
    for k in sorted(set(before) | set(after) | set(unknown)):
        if k.endswith("_hash") or k in ("id", "timeouts"):
            continue
        vb, va = before.get(k), after.get(k)
        if unknown.get(k) is True:
            if k in before and vb is not None:
                out.append(f"-  {k} = {_fmt(vb, _value_safe(k, False) and not _sens(bs, [k]))}")
            out.append(f"+  {k} = (connu après apply)")
            continue
        if vb == va:
            continue
        sensitive = _sens(bs, [k]) or _sens(as_, [k])
        if isinstance(vb, str) and isinstance(va, str) and "\n" in (vb + va) or (sensitive and isinstance(va or vb, str)):
            if isinstance(vb, str) and isinstance(va, str) and "\n" in (vb + va):
                out.append(f"!  {k}" + (" (sensible : chemins modifiés, valeurs en liste blanche)" if sensitive else ""))
                _diff_text(vb, va, "", sensitive, "    ", out)
            else:
                out.append(f"!  {k} (sensible, masqué)")
            continue
        if sensitive and not isinstance(va or vb, (dict, list)):
            out.append(f"!  {k} (sensible, masqué)")
            continue
        _diff_scalars({k: vb} if k in before else {}, {k: va} if k in after else {}, "", sensitive, "  ", out)
    return out


def _group_addr(addrs):
    """talos_machine.worker[0], [1], [2] -> talos_machine.worker[0..2] quand le diff est identique."""
    m = [re.match(r"^(.*)\[(\d+)\]$", a) for a in addrs]
    if len(addrs) > 1 and all(m) and len({x.group(1) for x in m}) == 1:
        idx = sorted(int(x.group(2)) for x in m)
        rng = f"{idx[0]}..{idx[-1]}" if idx == list(range(idx[0], idx[-1] + 1)) else ",".join(map(str, idx))
        return f"{m[0].group(1)}[{rng}]"
    return ", ".join(addrs)


def plan_diff_md(plan):
    groups = {}  # (actions, lignes) -> adresses
    for rc in plan.get("resource_changes", []):
        actions = rc["change"]["actions"]
        if actions in (["no-op"], ["read"]):
            continue
        try:
            lines = resource_diff(rc)
        except Exception as e:  # jamais bloquer le plan pour l'affichage
            lines = [f"!  (diff indisponible : {type(e).__name__})"]
        if len(lines) > MAX_LINES_RES:
            lines = lines[:MAX_LINES_RES] + [f"!  … {len(lines) - MAX_LINES_RES} ligne(s) de plus"]
        groups.setdefault(("/".join(actions), tuple(lines)), []).append(rc["address"])
    if not groups:
        return []
    body, total = [], 0
    for (act, lines), addrs in groups.items():
        head = f"# {_group_addr(addrs)} ({act}{f' ×{len(addrs)}' if len(addrs) > 1 else ''})"
        if total + len(lines) > MAX_LINES_TOTAL:
            body.append(f"# … diff tronqué ({MAX_LINES_TOTAL} lignes max)")
            break
        body += [head, *lines, ""]
        total += len(lines) + 2
    return ["", "<details><summary>Détail des changements (+/-, valeurs sensibles masquées)</summary>", "",
            "```diff", *body, "```", "", "</details>"]


md = ["<!-- terraform-plan -->", "### Terraform plan (prod)", ""]
if not rows:
    md.append("**No changes.**")
else:
    md += [f"**{len(rows)} ressource(s) modifiée(s)**, empreinte `{fingerprint}`", ""]
    if destroy:
        md += ["> [!CAUTION]", "> Destruction ou remplacement : l'apply CI refuse, à faire en local.", ""]
    if talos_to:
        md += ["> [!WARNING]", f"> Upgrade **Talos → {talos_to}** : reboot de chaque nœud, un par un (rolling avec contrôles de santé et switchover CNPG, arrêt au premier échec).", ""]
    if k8s_to:
        md += ["> [!WARNING]", f"> Upgrade **Kubernetes → {k8s_to}** via `talos_cluster` (upgrade-k8s).", ""]
    md += ["| Ressource | Action | Attributs |", "|---|---|---|"]
    md += [f"| `{a}` | {act} | {at} |" for a, act, at in rows]
    md += plan_diff_md(plan)
md += ["", "_Valeurs sensibles masquées (repo public). Plan complet : `terraform plan` en local._"]

with open(out_md, "w") as f:
    f.write("\n".join(md) + "\n")

with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as f:
    f.write(f"fingerprint={fingerprint}\nchanges={len(rows)}\ndestroy={str(destroy).lower()}\n"
            f"k8s_to={k8s_to}\ntalos_to={talos_to}\ntalos_images={' '.join(sorted(talos_images))}\n")
