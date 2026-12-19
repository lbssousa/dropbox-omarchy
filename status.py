import json
import os
import shutil
import subprocess
import sys
import heapq
import re
from pathlib import Path

import dropbox_api


# Fallback when the account is not connected to the Dropbox API: the base
# allocation of each plan, which misses referral and promo bonus space.
PLAN_QUOTAS = {
  "basic": 2_000_000_000,
  "plus": 2_000_000_000_000,
  "pro": 3_000_000_000_000,
  "professional": 3_000_000_000_000,
  "essentials": 3_000_000_000_000,
}


def read_info():
  info_path = Path.home() / ".dropbox" / "info.json"
  if not info_path.exists():
    return {}
  try:
    with info_path.open("r", encoding="utf-8") as handle:
      return json.load(handle)
  except (OSError, json.JSONDecodeError):
    return {}


def dropbox_account(info):
  for key in ("personal", "business"):
    account = info.get(key)
    if isinstance(account, dict):
      return account
  return {}


def command_output(command):
  try:
    completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=4)
  except (OSError, subprocess.TimeoutExpired):
    return 1, ""
  return completed.returncode, (completed.stdout + completed.stderr).strip()


# The same check `dropbox-cli running` makes, without the CLI's inverted exit code.
def daemon_running():
  try:
    pid = int((Path.home() / ".dropbox" / "dropbox.pid").read_text())
    return "dropbox" in Path(f"/proc/{pid}/cmdline").read_text().lower()
  except (OSError, ValueError):
    return False


def scan_dropbox(path, limit):
  total = 0
  counter = 0
  recent = []
  internal_names = {".dropbox", ".dropbox.cache"}
  try:
    for root, dirs, files in os.walk(path):
      # Internal metadata and staged downloads are not account files or stored usage.
      dirs[:] = [name for name in dirs if not (root == path and name in internal_names) and not os.path.islink(os.path.join(root, name))]
      for name in files:
        if root == path and name in internal_names:
          continue
        file_path = os.path.join(root, name)
        if os.path.islink(file_path):
          continue
        try:
          stat = os.stat(file_path)
        except OSError:
          continue
        total += stat.st_size
        rel = os.path.relpath(file_path, path)
        folder = os.path.dirname(rel)
        row = {
          "name": name,
          "path": file_path,
          "folder": "/" if folder in ("", ".") else folder,
          "modifiedTs": int(stat.st_mtime),
          "sizeBytes": stat.st_size,
        }
        counter += 1
        entry = (row["modifiedTs"], counter, row)
        if len(recent) < limit:
          heapq.heappush(recent, entry)
        else:
          heapq.heappushpop(recent, entry)
  except OSError:
    return 0, []
  rows = [entry[2] for entry in sorted(recent, reverse=True)]
  return total, rows


def account_space(app_key):
  """Quota fields from the Dropbox API, or {} when it cannot answer."""
  if not app_key:
    return {"spaceConnected": False, "spaceError": ""}
  try:
    reading = dropbox_api.space_usage(app_key)
  except dropbox_api.NotConnected as error:
    message = str(error)
    return {"spaceConnected": False, "spaceError": "" if message == "not connected" else message}
  except dropbox_api.ApiError as error:
    return {"spaceConnected": True, "spaceError": str(error)}
  return {
    "spaceConnected": True,
    "spaceError": reading.get("error", ""),
    "used": int(reading.get("used") or 0),
    "allocated": int(reading.get("allocated") or 0),
  }


def run_authorize(app_key):
  if not app_key:
    print("Set the Dropbox app key first: in the panel, or with omarchy bar set lbssousa.dropbox appKey <key>", file=sys.stderr)
    return 2
  try:
    dropbox_api.authorize(app_key, emit=lambda url: print(url, flush=True))
  except dropbox_api.ApiError as error:
    print(f"Dropbox authorization failed: {error}", file=sys.stderr)
    return 1
  print("connected", flush=True)
  return 0


# The desktop client's tray item id carries its pid ("dropbox-client-1563"),
# so a hidden entry goes stale every time Dropbox restarts.
TRAY_ITEM_ID = re.compile(r"^dropbox-client-\d+$")


def hide_tray_item(item_id):
  """Keep Dropbox's own tray icon in omarchy.tray's hidden list, as the
  built-in Dropbox widget does: the widget already shows the same thing.
  Drops ids from earlier Dropbox runs and leaves other hidden items alone."""
  if not TRAY_ITEM_ID.match(item_id):
    print(f"not a Dropbox tray item id: {item_id}", file=sys.stderr)
    return 2
  try:
    current = subprocess.run(["omarchy", "bar", "get", "omarchy.tray", "hidden"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
  except (OSError, subprocess.SubprocessError) as error:
    print(f"omarchy bar get failed: {error}", file=sys.stderr)
    return 1
  try:
    hidden = json.loads(current) if current else []
  except json.JSONDecodeError:
    hidden = []
  if not isinstance(hidden, list):
    hidden = []
  wanted = [entry for entry in hidden if not (isinstance(entry, str) and TRAY_ITEM_ID.match(entry))]
  wanted.append(item_id)
  if wanted == hidden:
    return 0
  result = subprocess.run(["omarchy", "bar", "set", "omarchy.tray", "hidden", json.dumps(wanted), "--json"],
                          capture_output=True, text=True, timeout=10)
  if result.returncode != 0:
    print(result.stderr.strip() or "omarchy bar set failed", file=sys.stderr)
  return result.returncode


def main():
  args = sys.argv[1:]
  app_key = os.environ.get("DROPBOX_APP_KEY", "").strip()
  if "--app-key" in args:
    index = args.index("--app-key")
    app_key = (args[index + 1] if index + 1 < len(args) else "").strip()
    del args[index:index + 2]
  if "--hide-tray-item" in args:
    index = args.index("--hide-tray-item")
    sys.exit(hide_tray_item(args[index + 1] if index + 1 < len(args) else ""))
  if "--authorize" in args:
    sys.exit(run_authorize(app_key))
  if "--disconnect" in args:
    dropbox_api.clear_tokens()
    print("disconnected")
    return

  limit = 25
  if args:
    try:
      limit = max(1, min(100, int(args[0])))
    except ValueError:
      limit = 25

  dropbox_cli = shutil.which("dropbox-cli")
  info = read_info()
  account = dropbox_account(info)
  account_path = account.get("path") if isinstance(account.get("path"), str) else ""
  plan = account.get("subscription_type") if isinstance(account.get("subscription_type"), str) else ""
  quota = PLAN_QUOTAS.get(plan.lower(), 0)
  authenticated = account_path != "" and Path(account_path).exists()

  running = False
  status_text = "Not installed"
  if dropbox_cli and not authenticated:
    # `dropbox-cli status` asks an unlinked daemon for a link URL, and each ask voids the one Log in opened.
    running = daemon_running()
    status_text = "Waiting to be linked to a Dropbox account" if running else "Stopped"
  elif dropbox_cli:
    status_exit, status_output = command_output([dropbox_cli, "status"])
    status_text = status_output if status_exit == 0 and status_output else "Stopped"
    lowered = status_text.lower()
    stopped = "not running" in lowered or "isn't running" in lowered or lowered == "stopped"
    running = status_exit == 0 and status_output != "" and not stopped

  status_only = "--status-only" in args
  used, files = scan_dropbox(account_path, limit) if authenticated and not status_only else (0, [])
  # A status-only poll leaves the API alone; the panel keeps the last numbers.
  if authenticated and not status_only:
    space = account_space(app_key)
  else:
    space = {"spaceConnected": False, "spaceError": ""}
  quota_source = "plan" if quota > 0 else ""
  if space.get("allocated"):
    # Account-wide numbers: the local scan misses selective-sync and online-only files.
    used = space["used"]
    quota = space["allocated"]
    quota_source = "api"
  usage_percent = (used / quota * 100) if quota > 0 else 0

  print(json.dumps({
    "ok": True,
    "statusOnly": status_only,
    "installed": dropbox_cli is not None,
    "running": running,
    "authenticated": authenticated,
    "statusText": status_text,
    "accountPath": account_path,
    "plan": plan,
    "usedBytes": used,
    "quotaBytes": quota,
    "usagePercent": usage_percent,
    "quotaKnown": quota > 0,
    "quotaSource": quota_source,
    "spaceApiConfigured": bool(app_key),
    "spaceConnected": space["spaceConnected"],
    "spaceError": space["spaceError"],
    "files": files,
  }))


if __name__ == "__main__":
  main()
