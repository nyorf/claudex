import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from claudex.config.launch import Launch
from claudex.domain.models import ModelRoute
from claudex.infrastructure.gateway_settings import GatewaySettingsStore
from claudex.infrastructure.happier import configure_happier


def main() -> None:
    if sys.platform not in {"darwin", "linux"}:
        raise SystemExit("The Happier discovery smoke requires macOS or Linux.")
    node = shutil.which("node")
    if node is None:
        raise SystemExit("Install Node.js to run the Happier discovery smoke.")
    installed = Path.home() / ".happier" / "cli" / "current"
    if installed.resolve().name != "0.2.29":
        raise SystemExit("The Happier discovery smoke supports installed Happier CLI 0.2.29.")
    package = installed / "package-dist"
    script = Path(__file__).with_suffix(".mjs")
    with TemporaryDirectory(prefix="claudex-happier-discovery-") as temporary:
        root = Path(temporary) / "private path's fixture"
        root.mkdir(mode=0o700)
        state = root / "state"
        store = GatewaySettingsStore(state)
        port = 49081
        primary = store.load(port, "synthetic-binding")
        route = ModelRoute("gpt-synthetic", "GPT synthetic", 272_000, {"high": "high"})
        pinned = ModelRoute("gpt-synthetic", "GPT synthetic pinned", 272_000, {"high": "high"})
        launch = Launch(
            "claudex-opus",
            {"claudex-opus": route, "claudex-astra-6-3": pinned},
            272_000,
            "test",
        )
        settings = launch.persistent_settings(
            f"http://127.0.0.1:{port}", primary, "high", environ={}
        )
        store.publish(port, "synthetic-binding", primary, settings, happier_token="h" * 48)
        config = configure_happier(state, port, store.snapshot(port))
        baseline = root / "baseline"
        baseline.mkdir(mode=0o700)
        old = json.loads((config / "settings.json").read_text())
        old.pop("apiKeyHelper", None)
        (baseline / "settings.json").write_text(json.dumps(old))
        env = {
            "HOME": str(root),
            "PATH": "/usr/bin:/bin",
            "TMPDIR": str(root),
        }
        result = subprocess.run(  # noqa: S603
            [node, str(script), str(package), str(config), str(baseline)],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode:
            if "Unsupported Happier" in result.stderr:
                raise SystemExit("The installed Happier resolver layout has changed.")
            if "The generated helper should allow discovery." in result.stderr:
                raise SystemExit("Happier could not discover models with the generated helper.")
            raise SystemExit("The installed Happier discovery smoke failed.")
        print(result.stdout.strip())


if __name__ == "__main__":
    main()
