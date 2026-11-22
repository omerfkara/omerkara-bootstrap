#!/usr/bin/env python3
"""Orchestrator yardımcıları — harici bağımlılık yok (PyYAML varsa kullanılır).

Kullanım:
  orch.py register deploy.yml           → POST /api/projects gövdesi (JSON)
  orch.py project  deploy.yml           → proje adı
  orch.py table  < yanit.json             → deployment listesini tablo olarak yaz
  orch.py field  <ad> < yanit.json        → tek alanı yaz (id, status ...)
  orch.py has-project <ad> < liste.json   → proje listede mi (çıkış kodu)
  orch.py envbody <.env>                  → POST /api/env/<proje> gövdesi

Yanıt biçimine toleranslıdır: [...], {"deployments": [...]}, {"data": [...]}
veya n8n'in [{"json": {...}}] biçimi.
"""
import json
import sys

# Orchestrator alan adları projeden projeye değişebildiği için her sütun için
# sırayla denenecek anahtarlar tutulur. Yeni bir ad çıkarsa buraya eklemek yeter.
FIELDS = {
    "id":        ("id", "deployment_id", "uuid", "pk"),
    "project":   ("project", "project_name", "name"),
    "server":    ("server", "target_runner", "runner", "target", "host", "machine"),
    "status":    ("status", "state", "result"),
    "trigger":   ("trigger", "triggered_by", "source", "event"),
    "timestamp": ("timestamp", "created_at", "started_at", "finished_at", "updated_at"),
    "ref":       ("ref", "branch", "commit", "sha"),
    "sha":       ("git_sha", "sha", "commit"),
    "url":       ("url", "log_url", "link"),
}


def pick(row, field):
    for key in FIELDS.get(field, (field,)):
        val = row.get(key)
        if val not in (None, ""):
            return val
    return ""


def rows(data):
    """Yanıtın hangi biçimde geldiğinden bağımsız olarak kayıt listesi döndürür."""
    if isinstance(data, dict):
        for key in ("deployments", "data", "items", "results", "rows"):
            if isinstance(data.get(key), list):
                return rows(data[key])
        return [data] if data else []
    out = []
    for row in data if isinstance(data, list) else []:
        if isinstance(row, dict) and isinstance(row.get("json"), dict):
            row = row["json"]
        if isinstance(row, dict):
            out.append(row)
    return out


def load_stdin():
    raw = sys.stdin.read().strip()
    if not raw:
        return []
    try:
        return rows(json.loads(raw))
    except json.JSONDecodeError:
        print(f"! orchestrator JSON döndürmedi: {raw[:200]}", file=sys.stderr)
        sys.exit(1)


def parse_yaml(path):
    """deploy.yml'i okur. PyYAML varsa onu kullanır.

    Yoksa: 'anahtar: değer' ve girintiyle iç içe geçmiş eşlemeleri çözen küçük
    bir ayrıştırıcı devreye girer. Liste ve çok satırlı değer desteklemez —
    deploy.yml bu alt kümede tutulmalıdır (Pi/macOS'ta PyYAML olmayabilir).
    """
    try:
        import yaml  # noqa
        with open(path, encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except ImportError:
        pass
    root = {}
    stack = [(-1, root)]  # (girinti, o seviyedeki sözlük)
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].rstrip()
            if not line.strip() or ":" not in line:
                continue
            indent = len(line) - len(line.lstrip())
            key, _, val = line.strip().partition(":")
            key, val = key.strip(), val.strip().strip("'\"")
            while len(stack) > 1 and indent <= stack[-1][0]:
                stack.pop()
            parent = stack[-1][1]
            if val:
                parent[key] = val
            else:
                child = {}
                parent[key] = child
                stack.append((indent, child))
    return root


def cmd_register(argv):
    """deploy.yml → POST /api/projects gövdesi.

    Orchestrator'ın beklediği alanlar: name, git_url, target_runner,
    build_command, deploy_command (+ repo_path, env_file, ios_secrets_dir,
    watch_paths, environment, notifications). Boş değerler gövdeye konmaz.

    repo_path, runner üzerindeki checkout dizinidir; init (ilk clone) onsuz
    422 döner. env_file verilirse orchestrator her deploy öncesi vault'taki
    env:<proje> blob'unu o yola yazar.
    """
    spec = parse_yaml(argv[0])
    body = {}
    for key in ("name", "git_url", "target_runner", "build_command",
                "deploy_command", "repo_path", "env_file", "ios_secrets_dir",
                "environment", "notifications"):
        val = spec.get(key)
        if isinstance(val, str) and val.strip():
            body[key] = val.strip()
        elif val not in (None, "", {}, []):
            body[key] = val

    # watch_paths: mini ayrıştırıcı liste bilmediği için virgülle ayrılmış yazılır
    wp = spec.get("watch_paths")
    if isinstance(wp, str) and wp.strip():
        body["watch_paths"] = [p.strip() for p in wp.split(",") if p.strip()]
    elif isinstance(wp, list) and wp:
        body["watch_paths"] = wp

    # Yeni kayıtta orchestrator bunların hepsini zorunlu tutuyor; güncellemede
    # göndermediğin alan korunuyor ama boş göndermek üzerine yazar. Bu yüzden
    # boş bırakmak yerine kullanıcıdan doldurmasını istiyoruz.
    required = ("name", "git_url", "target_runner", "build_command", "deploy_command")
    missing = [k for k in required if not body.get(k)]
    if missing:
        print("! deploy.yml içinde doldurulmamış alan: " + ", ".join(missing),
              file=sys.stderr)
        sys.exit(1)

    # Orchestrator git_url'i HTTPS bekliyor; SSH biçimi kayıtta kabul edilse bile
    # runner klonlarken başarısız olur
    if not body["git_url"].startswith("https://"):
        print("! git_url HTTPS olmalı (https://github.com/<kullanıcı>/<repo>.git): "
              + body["git_url"], file=sys.stderr)
        sys.exit(1)

    runners = ("pi", "ubuntu", "macos")
    if body["target_runner"] not in runners:
        print("! target_runner şunlardan biri olmalı: " + ", ".join(runners),
              file=sys.stderr)
        sys.exit(1)

    # repo_path mutlak yol olmalı: init onu kullanarak klonluyor
    rp = body.get("repo_path")
    if rp and not rp.startswith("/"):
        print("! repo_path mutlak yol olmalı (ör. /home/omer/<proje>): " + rp,
              file=sys.stderr)
        sys.exit(1)

    print(json.dumps(body))


def cmd_project(argv):
    """deploy.yml'deki proje adını yazar (URL'de kullanılır)."""
    spec = parse_yaml(argv[0])
    name = spec.get("name") or ""
    if not name:
        print("! deploy.yml içinde 'name' yok", file=sys.stderr)
        sys.exit(1)
    print(name)


def cmd_get(argv):
    """deploy.yml'den tek bir alanı yazar: orch.py get <anahtar> <dosya>"""
    spec = parse_yaml(argv[1])
    val = spec.get(argv[0])
    if isinstance(val, str) and val.strip():
        print(val.strip())


def cmd_errors(argv):
    """FastAPI 422 gövdesini okunur satırlara çevirir."""
    raw = sys.stdin.read().strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        print("  " + raw[:300])
        return
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, str):
        print("  " + detail)
        return
    if not isinstance(detail, list):
        print("  " + json.dumps(data)[:300])
        return
    for item in detail:
        if not isinstance(item, dict):
            continue
        loc = [str(x) for x in item.get("loc", []) if x != "body"]
        print(f"  {'.'.join(loc) or '?'}: {item.get('msg', '')}")


def cmd_table(argv):
    data = load_stdin()
    limit = int(argv[0]) if argv and argv[0].isdigit() else 10
    data = data[:limit]
    if not data:
        print("  kayıt yok")
        return
    cols = ("id", "project", "server", "status", "trigger", "sha", "timestamp")
    table = []
    for r in data:
        row = [str(pick(r, c)) for c in cols]
        row[5] = row[5][:7]  # kısa SHA
        row[6] = row[6][:19].replace("T", " ")  # saniyeye kadar, UTC
        table.append(row)
    widths = [max(len(c), *(len(r[i]) for r in table)) for i, c in enumerate(cols)]
    fmt = "  ".join("{:<%d}" % w for w in widths)
    print("  " + fmt.format(*(c.upper() for c in cols)))
    for row in table:
        print("  " + fmt.format(*row))


def cmd_field(argv):
    data = load_stdin()
    if data:
        print(pick(data[0], argv[0]))


def cmd_has_project(argv):
    """stdin'deki proje listesinde ad var mı? (çıkış kodu: 0 var, 1 yok)

    'omk deploy' ilk bağlantıda kaydın yayılmasını bununla bekler."""
    if not argv:
        print("! kullanım: orch.py has-project <ad>", file=sys.stderr)
        sys.exit(2)
    name = argv[0]
    for row in load_stdin():
        if pick(row, "project") == name:
            sys.exit(0)
    sys.exit(1)


def cmd_deploy_state(argv):
    """stdin'deki proje deployment listesinden 'omk deploy' kararı (#1127).

    Çıktı: 'active <id>' (kuyrukta/çalışan var), 'cloned' (en az bir deployment
    bitmiş: runner'da klon var, /init gerekmez) ya da 'none' (ilk bağlantı)."""
    data = load_stdin()
    runner = argv[0] if argv else ""
    for row in data:
        if pick(row, "status") in ("queued", "running"):
            print("active " + str(pick(row, "id")))
            return
    # Hedef runner değiştiyse eski runner'daki başarılı kayıt klon kanıtı değildir.
    if any(pick(row, "status") in ("done", "success")
           and (not runner or pick(row, "server") == runner) for row in data):
        print("cloned")
        return
    print("none")


def cmd_project_runner(argv):
    """stdin'deki proje listesinden <ad> projesinin target_runner'ı (yoksa boş)."""
    for row in load_stdin():
        if row.get("name") == argv[0]:
            print(row.get("target_runner") or "")
            return


def cmd_envbody(argv):
    """.env dosyası → POST /api/env/<proje> gövdesi.

    Dosya olduğu gibi gönderilir (yorumlar dahil); değerler hiçbir yere
    yazdırılmaz. Boş dosya orchestrator tarafından reddedilir, burada da
    erken hata veririz."""
    if not argv:
        print("! kullanım: orch.py envbody <dosya>", file=sys.stderr)
        sys.exit(2)
    with open(argv[0], "r", encoding="utf-8") as handle:
        content = handle.read()
    if not any("=" in line and not line.lstrip().startswith("#")
               for line in content.splitlines()):
        print("! env dosyasında değişken yok: " + argv[0], file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"content": content}))


def main():
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    mode, argv = sys.argv[1], sys.argv[2:]
    handlers = {"register": cmd_register, "project": cmd_project,
                "errors": cmd_errors, "get": cmd_get,
                "table": cmd_table, "field": cmd_field,
                "has-project": cmd_has_project, "envbody": cmd_envbody,
                "deploy-state": cmd_deploy_state,
                "project-runner": cmd_project_runner}
    if mode not in handlers:
        print(f"bilinmeyen mod: {mode}", file=sys.stderr)
        sys.exit(2)
    handlers[mode](argv)


if __name__ == "__main__":
    main()
