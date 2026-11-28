#!/usr/bin/env python3
"""
PyViCare Manager for LoxBerry Vitoconnect Plugin
Handles PyViCare package status, PyPI version checks, upgrades, and venv management.
"""

import os
import re
import sys
import json
import argparse
import subprocess
import urllib.request
import urllib.error
from pathlib import Path

# Standard LoxBerry paths
LBHOMEDIR = os.environ.get("LBHOMEDIR", "/opt/loxberry")
PLUGIN_NAME = "Vitoconnect"
DEFAULT_VENVPATTH = Path(LBHOMEDIR) / "data" / "plugins" / PLUGIN_NAME / "venv"
PID_FILE = Path("/run/shm") / f"{PLUGIN_NAME}.pid"
FALLBACK_PID_FILE = Path("/tmp") / f"{PLUGIN_NAME}.pid"


def parse_version_tuple(v_str: str):
    """Parse a clean numeric release version (e.g. '2.54.0') into an integer tuple.
    Returns None for pre-releases (alpha/beta/rc/dev) so they are not promoted as stable.
    """
    if not v_str or not isinstance(v_str, str):
        return None
    s = v_str.strip()
    if not re.match(r"^\d+(\.\d+)*$", s):
        return None
    return tuple(int(p) for p in s.split("."))


def _cmp_tuples(a, b):
    """Compare two numeric version tuples with zero-padding on the shorter tail."""
    max_len = max(len(a), len(b))
    pa = a + (0,) * (max_len - len(a))
    pb = b + (0,) * (max_len - len(b))
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def python_matches_spec(py_tuple, spec_str: str) -> bool:
    """Check whether py_tuple satisfies a PEP 440 requires_python specifier string."""
    if not spec_str or not spec_str.strip() or not py_tuple:
        return True
    for raw_clause in spec_str.split(","):
        clause = raw_clause.strip()
        if not clause:
            continue
        m = re.match(r"^(>=|<=|!=|==|~=|>|<)\s*(.+)$", clause)
        if not m:
            return True
        op, ver_raw = m.group(1), m.group(2).strip()
        wildcard = ver_raw.endswith(".*")
        if wildcard:
            ver_clean = ver_raw[:-2]
            req = parse_version_tuple(ver_clean)
            if req is None:
                return True
            prefix_match = py_tuple[:len(req)] == req
            if op == "==":
                if not prefix_match:
                    return False
            elif op == "!=":
                if prefix_match:
                    return False
            continue

        req = parse_version_tuple(ver_raw)
        if req is None:
            return True
        cmp_val = _cmp_tuples(py_tuple, req)
        if op == ">=" and cmp_val < 0:
            return False
        elif op == "<=" and cmp_val > 0:
            return False
        elif op == ">" and cmp_val <= 0:
            return False
        elif op == "<" and cmp_val >= 0:
            return False
        elif op == "==" and cmp_val != 0:
            return False
        elif op == "!=" and cmp_val == 0:
            return False
        elif op == "~=":
            if cmp_val < 0:
                return False
            upper = req[:-1] + (req[-1] + 1,) if len(req) > 1 else (req[0] + 1,)
            # PEP 440 ~= X.Y requires >= X.Y and == X.* (so < (X+1,))
            upper_prefix = req[:-2] + (req[-2] + 1,) if len(req) >= 2 else (req[0] + 1,)
            if _cmp_tuples(py_tuple, upper_prefix) >= 0:
                return False
    return True


def get_venv_path(custom_path=None):
    if custom_path:
        return Path(custom_path)
    # Check environment or default
    lbpdata = os.environ.get("LBPDATA")
    if lbpdata:
        return Path(lbpdata) / PLUGIN_NAME / "venv"
    # Local fallback relative to repo if running locally
    local_venv = Path(__file__).resolve().parent.parent / "data" / "venv"
    if local_venv.exists():
        return local_venv
    return DEFAULT_VENVPATTH


def get_venv_python_version(venv_dir: Path):
    """Return (version_str, version_tuple) for the Python binary inside venv_dir."""
    python_bin = venv_dir / "bin" / "python3"
    if not python_bin.exists():
        python_bin = venv_dir / "bin" / "python"
    if python_bin.exists():
        try:
            cmd = [
                str(python_bin),
                "-c",
                "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if res.returncode == 0 and res.stdout.strip():
                v_str = res.stdout.strip()
                v_tup = parse_version_tuple(v_str)
                if v_tup:
                    return v_str, v_tup
        except Exception:
            pass
    v_tup = (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)
    return f"{v_tup[0]}.{v_tup[1]}.{v_tup[2]}", v_tup


def get_installed_version(venv_dir: Path):
    """Retrieve currently installed PyViCare version from venv."""
    pip_bin = venv_dir / "bin" / "pip"
    python_bin = venv_dir / "bin" / "python3"
    if not python_bin.exists():
        python_bin = venv_dir / "bin" / "python"
    
    if not python_bin.exists():
        return None

    try:
        cmd = [str(python_bin), "-c", "import PyViCare; print(PyViCare.__version__)"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass

    # Fallback to pip show
    if pip_bin.exists():
        try:
            cmd = [str(pip_bin), "show", "PyViCare"]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    if line.startswith("Version:"):
                        return line.split(":", 1)[1].strip()
        except Exception:
            pass

    return None


def get_pypi_version(py_tuple=None):
    """Fetch latest PyViCare release information (and highest Python-compatible release) from PyPI API."""
    url = "https://pypi.org/pypi/PyViCare/json"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "LoxBerry-Vitoconnect/2.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            if response.status == 200:
                data = json.loads(response.read().decode("utf-8"))
                info = data.get("info", {})
                latest_overall = info.get("version")
                latest_req_py = (info.get("requires_python") or "").strip()

                best_compat_ver = None
                best_compat_tup = None
                releases = data.get("releases", {})
                if py_tuple and isinstance(releases, dict):
                    for ver_str, files in releases.items():
                        ver_tup = parse_version_tuple(ver_str)
                        if ver_tup is None or not isinstance(files, list) or not files:
                            continue
                        compatible = False
                        for f_meta in files:
                            if not isinstance(f_meta, dict) or f_meta.get("yanked"):
                                continue
                            req_py = (f_meta.get("requires_python") or "").strip()
                            if python_matches_spec(py_tuple, req_py):
                                compatible = True
                                break
                        if compatible:
                            if best_compat_tup is None or _cmp_tuples(ver_tup, best_compat_tup) > 0:
                                best_compat_tup = ver_tup
                                best_compat_ver = ver_str

                return {
                    "version": latest_overall,
                    "requires_python": latest_req_py,
                    "compatible_version": best_compat_ver or latest_overall,
                    "releases_count": len(releases),
                }
    except Exception as e:
        return {"error": str(e)}
    return {"error": "Unknown error querying PyPI"}


def is_daemon_running():
    """Check if vitoconnect daemon is currently running."""
    for pidfile in [PID_FILE, FALLBACK_PID_FILE]:
        if pidfile.exists():
            try:
                pid = int(pidfile.read_text().strip())
                # Check if process with this PID is running
                os.kill(pid, 0)
                return True
            except (ValueError, ProcessLookupError, PermissionError):
                continue
    return False


def setup_venv(venv_dir: Path):
    """Create virtual environment and install PyViCare and paho-mqtt."""
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    if not venv_dir.exists():
        cmd = [sys.executable, "-m", "venv", str(venv_dir)]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            return {"success": False, "error": f"Failed to create venv: {res.stderr}"}

    pip_bin = venv_dir / "bin" / "pip"
    if not pip_bin.exists():
        return {"success": False, "error": "pip not found in venv"}

    # Upgrade pip and install packages
    upgrade_cmd = [str(pip_bin), "install", "--upgrade", "pip"]
    subprocess.run(upgrade_cmd, capture_output=True)

    install_cmd = [str(pip_bin), "install", "PyViCare", "paho-mqtt"]
    res = subprocess.run(install_cmd, capture_output=True, text=True)
    if res.returncode == 0:
        version = get_installed_version(venv_dir)
        return {"success": True, "installed_version": version}
    else:
        return {"success": False, "error": res.stderr}


def upgrade_pyvicare(venv_dir: Path, target_version=None):
    """Upgrade or install specific version of PyViCare inside venv."""
    pip_bin = venv_dir / "bin" / "pip"
    if not pip_bin.exists():
        # Try setting up venv first
        setup_res = setup_venv(venv_dir)
        if not setup_res.get("success"):
            return setup_res

    old_version = get_installed_version(venv_dir)
    pkg = f"PyViCare=={target_version}" if target_version else "PyViCare"
    cmd = [str(pip_bin), "install", "--upgrade", pkg]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode == 0:
            new_version = get_installed_version(venv_dir)
            py_ver_str, py_tuple = get_venv_python_version(venv_dir)
            updated = (new_version != old_version)
            if not updated and old_version:
                pypi_data = get_pypi_version(py_tuple)
                pypi_latest = pypi_data.get("version")
                req_py = pypi_data.get("requires_python") or ""
                latest_tup = parse_version_tuple(pypi_latest) if pypi_latest else None
                new_tup = parse_version_tuple(new_version)
                if latest_tup and new_tup and _cmp_tuples(latest_tup, new_tup) > 0:
                    req_hint = f" Python {req_py}" if req_py else " eine neuere Python-Version"
                    msg = (
                        f"PyViCare {new_version} ist bereits die neueste kompatible Version für Python {py_ver_str}. "
                        f"Version {pypi_latest} benötigt{req_hint}."
                    )
                else:
                    msg = f"PyViCare {new_version} ist bereits aktuell."
            elif updated:
                msg = f"PyViCare erfolgreich von {old_version} auf {new_version} aktualisiert!"
            else:
                msg = f"PyViCare {new_version} installiert."

            return {
                "success": True,
                "updated": updated,
                "old_version": old_version,
                "version": new_version,
                "python_version": py_ver_str,
                "message": msg,
            }
        else:
            return {
                "success": False,
                "error": res.stderr or res.stdout,
            }
    except Exception as e:
        return {"success": False, "error": str(e)}


def main():
    parser = argparse.ArgumentParser(description="PyViCare Package & Venv Manager for LoxBerry")
    parser.add_argument("--info", action="store_true", help="Print status info as JSON")
    parser.add_argument("--upgrade", action="store_true", help="Upgrade PyViCare to latest version")
    parser.add_argument("--install-version", type=str, help="Install specific PyViCare version")
    parser.add_argument("--setup-venv", action="store_true", help="Initialize venv and required packages")
    parser.add_argument("--venv", type=str, help="Custom path to venv")

    args = parser.parse_args()
    venv_dir = get_venv_path(args.venv)

    if args.setup_venv:
        result = setup_venv(venv_dir)
        print(json.dumps(result, indent=2))
        return 0 if result.get("success") else 1

    if args.upgrade:
        result = upgrade_pyvicare(venv_dir)
        print(json.dumps(result, indent=2))
        return 0 if result.get("success") else 1

    if args.install_version:
        result = upgrade_pyvicare(venv_dir, target_version=args.install_version)
        print(json.dumps(result, indent=2))
        return 0 if result.get("success") else 1

    # Default is --info
    installed = get_installed_version(venv_dir)
    py_ver_str, py_tuple = get_venv_python_version(venv_dir)
    pypi_data = get_pypi_version(py_tuple)
    latest_overall = pypi_data.get("version")
    latest_req_py = pypi_data.get("requires_python") or ""
    latest_compat = pypi_data.get("compatible_version") or latest_overall

    inst_tup = parse_version_tuple(installed) if installed else None
    compat_tup = parse_version_tuple(latest_compat) if latest_compat else None
    overall_tup = parse_version_tuple(latest_overall) if latest_overall else None

    update_available = False
    if inst_tup and compat_tup:
        update_available = _cmp_tuples(compat_tup, inst_tup) > 0
    elif installed and latest_compat:
        update_available = (installed != latest_compat)

    python_too_old_for_latest = False
    if overall_tup and compat_tup:
        python_too_old_for_latest = _cmp_tuples(overall_tup, compat_tup) > 0

    status = {
        "installed_version": installed,
        "latest_pypi_version": latest_overall,
        "latest_pypi_requires_python": latest_req_py,
        "latest_compatible_version": latest_compat,
        "python_version": py_ver_str,
        "python_too_old_for_latest": python_too_old_for_latest,
        "update_available": update_available,
        "venv_exists": venv_dir.exists(),
        "venv_path": str(venv_dir),
        "daemon_running": is_daemon_running(),
    }
    print(json.dumps(status, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
