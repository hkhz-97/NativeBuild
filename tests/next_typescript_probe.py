"""Time Next's two TypeScript children only in an offline diagnostic checkout."""
import hashlib

from measure_preflight import quick_app, require


LAUNCHER_SHA256 = "9462f0a83eb0c24e7cd1c33d22abade44e63664ff2897a74ddb88b70abe3c16a"
SPAWN = b"        const child = (0, _crossspawn.default)(process.execPath, [\n"
CLOSE = b"        child.on('close', (code, signal)=>{\n"
START = b"        const nbStart = process.hrtime.bigint();\n"
RECORD = b"""            const nbStop = process.hrtime.bigint();
            const span = require('../../build/build-context').NextBuildContext.nextBuildSpan;
            const attempts = span.attrs.nativebuildTsc ?? [];
            const modes = args.filter(arg => arg === '--showConfig' || arg === '--noEmit');
            let kind = 'invalid';
            if (!settled && code === 0 && signal === null && modes.length === 1) {
                if (captureOutput === true && modes[0] === '--showConfig') kind = 'show_config';
                if (captureOutput === false && modes[0] === '--noEmit') kind = 'no_emit';
            }
            attempts.push([kind, Number(nbStart / 1000n), Number((nbStop - nbStart) / 1000n)]);
            span.setAttribute('nativebuildTsc', attempts);
"""


def instrument(raw):
    require(raw.count(SPAWN) == raw.count(CLOSE) == 1 and raw.index(SPAWN) < raw.index(CLOSE),
            "Expected one Next.js TypeScript spawn and close")
    return raw.replace(SPAWN, START + SPAWN).replace(CLOSE, CLOSE + RECORD)


def install_typescript_probe(project, root) -> None:
    require(root.name.startswith("nativebuild-quick-") and project == root / "app"
            and project.is_absolute() and project.resolve() == project, "Expected a disposable quick app")
    launcher = project / "node_modules/next/dist/lib/typescript/runTypeScriptCli.js"
    raw = quick_app.fixture.regular(launcher)
    require(hashlib.sha256(raw).hexdigest() == LAUNCHER_SHA256, "Unexpected Next.js TypeScript launcher")
    launcher.write_bytes(instrument(raw))
