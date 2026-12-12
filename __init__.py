"""Agenda, Hermes adapter: registers the `agenda` tool and a pre_llm_call hook over the shared core.

The logic lives in core/agenda.py (shared with every other agent's adapter). This file only maps
Hermes onto it: the data dir is $HERMES_HOME/agenda of the active profile, settings come from
plugins.entries.agenda.settings, and hard-deadline alarms use `hermes wake` or `hermes cron`.
"""
import importlib.util, os
from pathlib import Path


def _load(name):
    path = Path(__file__).resolve().parent / "core" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"agenda_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


core = _load("agenda")
HermesAlarms = _load("hermes_alarms").HermesAlarms
SCHEMA = core.SCHEMA
client = _load("client").Client(core)
handle = client.handle

_CTX = None  # PluginContext, set in register(); settings come only through it


def _home():
    """Active Hermes home, resolved per call so a process serving several profiles uses the right one."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))


def _setting(key):
    return _CTX.get_config(key) if _CTX else None


def _cfg(*keys, default=None):
    try:
        from hermes_cli.config import cfg_get, load_config
        return cfg_get(load_config(), *keys, default=default)
    except Exception:
        return default


def _truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _wake_enabled():
    """True when the wake plugin is enabled in this profile (plugins.enabled, not plugins.disabled)."""
    enabled, disabled = _cfg("plugins", "enabled", default=[]), _cfg("plugins", "disabled", default=[])
    return isinstance(enabled, list) and "wake" in enabled and not (isinstance(disabled, list) and "wake" in disabled)


def _cron_blocked():
    """Inside a cron run, scheduling a new cron job needs cron.allow_agent_scheduling (same switch as core's cronjob tool)."""
    try:
        from gateway.session_context import get_session_env
        in_cron = _truthy(get_session_env("HERMES_CRON_SESSION", ""))
    except Exception:
        in_cron = _truthy(os.environ.get("HERMES_CRON_SESSION", ""))
    return in_cron and not _truthy(_cfg("cron", "allow_agent_scheduling", default=False))


def on_pre_llm_call(**kw):
    try:
        sid = str(kw.get("session_id") or "")
        if not sid or kw.get("parent_session_id"):
            return None  # subagent turns get nothing
        text, _ = client.due_now(sid, first_turn=bool(kw.get("is_first_turn")))
        return {"context": text} if text else None
    except Exception:
        return None


def register(ctx):
    global _CTX
    _CTX = ctx
    core.configure(
        data_dir=lambda: _home() / "agenda",
        setting=_setting,
        alarms=HermesAlarms(
            home=_home,
            backend=lambda: core.setting("reminders", "wake" if _wake_enabled() else "cron"),
            deliver=lambda: core.setting("cron_deliver", "local"),
            cron_blocked=_cron_blocked,
        ),
    )
    ctx.register_tool(name="agenda", toolset="agenda", schema=SCHEMA, handler=handle, emoji="📋")
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
