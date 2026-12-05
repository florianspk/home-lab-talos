#!/usr/bin/env python3
"""Vérifie qu'une image d'upgrade Talos (Image Factory) est utilisable AVANT le merge.

Usage : talos_image_check.py summary.md IMAGE [IMAGE ...]
  IMAGE = factory.talos.dev/<installer|nocloud-installer>/<schematic>:v<version>

Pour chaque image :
  1. les extensions officielles du schematic (qemu-guest-agent, drbd, spin...) existent
     toutes pour cette version de Talos ;
  2. le manifest de l'installer existe sur factory.talos.dev.
Ajoute un tableau à summary.md ; code de sortie 1 si une vérification échoue.
Aucune valeur sensible : schematic et versions sont déjà publics dans le repo.
"""
import json
import re
import sys
import urllib.error
import urllib.request

FACTORY = "https://factory.talos.dev"
MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
IMAGE_RE = re.compile(r"^factory\.talos\.dev/(?P<repo>[a-z-]+)/(?P<schematic>[0-9a-f]{64}):(?P<tag>v[0-9][^@\s]*)$")


def http(url, method="GET", accept=None, timeout=300):
    req = urllib.request.Request(url, method=method)
    if accept:
        req.add_header("Accept", accept)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode() if method == "GET" else ""


def schematic_extensions(schematic):
    # YAML simple : on lit la liste officialExtensions sans dépendance PyYAML
    body = http(f"{FACTORY}/schematics/{schematic}")
    exts, inside = [], False
    for line in body.splitlines():
        if re.match(r"^\s*officialExtensions:\s*$", line):
            inside = True
            continue
        if inside:
            m = re.match(r"^\s*-\s*(\S+)\s*$", line)
            if m:
                exts.append(m.group(1))
            else:
                break
    return exts


def check(image):
    m = IMAGE_RE.match(image)
    if not m:
        return False, [f"format d'image inattendu `{image}`"]
    repo, schematic, tag = m["repo"], m["schematic"], m["tag"]
    errors, notes = [], []

    try:
        wanted = schematic_extensions(schematic)
    except urllib.error.URLError as e:
        return False, [f"schematic introuvable sur Image Factory ({e})"]
    if not wanted:
        errors.append("aucune extension dans le schematic (drbd/spin/qemu-guest-agent perdus ?)")

    try:
        available = {e["name"]: e.get("ref", "").rsplit(":", 1)[-1]
                     for e in json.loads(http(f"{FACTORY}/version/{tag}/extensions/official"))}
    except (urllib.error.URLError, ValueError) as e:
        return False, [f"version Talos {tag} inconnue d'Image Factory ({e})"]
    for ext in wanted:
        if ext in available:
            notes.append(f"`{ext.split('/')[-1]}` {available[ext]}")
        else:
            errors.append(f"extension `{ext}` absente pour Talos {tag}")

    if not errors:
        # L'installer est généré à la demande : un 200 sur le manifest garantit qu'il est téléchargeable
        try:
            http(f"{FACTORY}/v2/{repo}/{schematic}/manifests/{tag}", method="HEAD", accept=MANIFEST_ACCEPT)
        except urllib.error.URLError as e:
            errors.append(f"installer `{repo}:{tag}` introuvable ({e})")

    return not errors, errors or notes


def main():
    out_md, images = sys.argv[1], sorted(set(sys.argv[2:]))
    ok_all = True
    md = ["", "#### Image d'upgrade Talos (Image Factory)", "", "| Image | Résultat |", "|---|---|"]
    for image in images:
        ok, details = check(image)
        ok_all &= ok
        short = re.sub(r"/[0-9a-f]{64}:", lambda x: f"/{x.group(0)[1:9]}…:", image)
        md.append(f"| `{short}` | {'✅' if ok else '❌'} {', '.join(details)} |")
        print(("OK  " if ok else "ERR ") + image + " : " + ", ".join(details))
    if not ok_all:
        md += ["", "> [!CAUTION]",
               "> Image d'upgrade inutilisable : ne pas merger (l'apply échouerait ou perdrait des extensions)."]
    with open(out_md, "a") as f:
        f.write("\n".join(md) + "\n")
    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()
