"""Alembic head auto-resolution for generated migration down_revision."""
from pathlib import Path


def resolve_alembic_head(config_path=None, script_location=None) -> str | None:
    """Resolve the single Alembic head revision from an alembic.ini or script directory."""
    if not config_path and not script_location:
        return None
    if config_path and script_location:
        raise ValueError("Set only one of SCHEMAFLOW_ALEMBIC_CONFIG or SCHEMAFLOW_ALEMBIC_SCRIPT_LOCATION")

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    if config_path:
        cfg_file = Path(config_path)
        if not cfg_file.is_file():
            raise FileNotFoundError(f"Alembic config not found: {config_path}")
        cfg = Config(str(cfg_file))
        loc = cfg.get_main_option("script_location")
        if loc and not Path(loc).is_absolute():
            candidate = (cfg_file.resolve().parent / loc).resolve()
            if candidate.exists():
                cfg.set_main_option("script_location", str(candidate))
        script = ScriptDirectory.from_config(cfg)
    else:
        loc_dir = Path(script_location)
        if not loc_dir.is_dir():
            raise FileNotFoundError(f"Alembic script_location not found: {script_location}")
        script = ScriptDirectory(str(loc_dir))

    heads = list(script.get_heads())
    if not heads:
        return None
    if len(heads) > 1:
        raise RuntimeError(f"Multiple Alembic heads found ({', '.join(heads)}); merge heads or set down_revision manually")
    return heads[0]
