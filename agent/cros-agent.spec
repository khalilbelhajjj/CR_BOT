# PyInstaller spec for CROS-Agent, the program a maker runs on his own PC.
#
# Built by scripts/build_agent.ps1, never by hand: the script makes the venv,
# runs this, and adds FFmpeg, the face model and the font beside the .exe.
#
# One folder, not one file: a one-file build unpacks ~400 MB into a temp
# folder on every start, which on a friend's laptop is a minute of nothing.
#
# The excludes are the other half of tests/unit/test_agent_boundary.py: that
# test proves the agent does not import the decision engine or the database;
# these make sure the package does not carry them either, even where a
# TYPE_CHECKING import or a lazy name would let PyInstaller's scan find them.

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).resolve().parent  # noqa: F821 - defined by PyInstaller
SRC = ROOT / "src"

datas = []
# Only the render policy: the ethical, economic and content policies are the
# operator's decisions and stay on his machine.
datas += collect_data_files("cros.core.policies", includes=["render_policy.yaml"])
# faster-whisper ships its voice-activity model as package data.
datas += collect_data_files("faster_whisper")

binaries = []
binaries += collect_dynamic_libs("ctranslate2")

hiddenimports = []
hiddenimports += collect_submodules("cros.agent")
hiddenimports += collect_submodules("cros.infrastructure.video")
hiddenimports += ["cros.infrastructure.providers.whisper"]

excludes = [
    "cros.campaign",
    "cros.api",
    "cros.control",
    "cros.cli",
    "cros.infrastructure.postgres",
    "cros.infrastructure.workers",
    "cros.infrastructure.providers.wiring",
    "cros.infrastructure.publishing",
    "cros.infrastructure.measurement",
    "sqlalchemy",
    "alembic",
    "psycopg",
    "celery",
    "kombu",
    "redis",
    "fastapi",
    "starlette",
    "uvicorn",
    "boto3",
    "botocore",
    "tkinter",
]

a = Analysis(
    [str(SRC / "cros" / "agent" / "__main__.py")],
    pathex=[str(SRC)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CROS-Agent",
    console=True,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="CROS-Agent")
