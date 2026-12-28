"""Include the preflight type graph in a disposable Next.js verification build."""
import hashlib
import json

from measure_preflight import quick_app, quick_tests, quick_types, require, type_graph_files


ROUTE = quick_types.PROBE.with_name("route.ts")
HANDLER = b"""import { version } from "./version";
import * as catalog from "../../src/catalog";

export const dynamic = "force-static";

export function GET() {
  const groups: Record<string, Record<string, { id: number; version: string }>> = catalog;
  for (let group = 0; group < 16; group++) {
    for (let item = 0; item < 16; item++) {
      const entry = groups[`group${group}`][`item${item}`];
      if (entry.id !== group * 16 + item || entry.version !== version) {
        throw new Error("Stale catalog entry");
      }
    }
  }
  return new Response(version);
}
"""


def install(project):
    route = project / ROUTE
    template = quick_app.fixture.FIXTURE / ROUTE
    require(route != template and quick_app.fixture.regular(route) == quick_app.fixture.regular(template),
            "Expected the original route in a disposable checkout")
    generated = type_graph_files()
    quick_tests.generated_files(project, generated)
    route.write_bytes(HANDLER)
    return generated


def check(project, path, prefix, generated):
    """Validate compiler evidence outside the measured request."""
    data = json.loads(quick_app.fixture.regular(path))
    names, infos = data["fileNames"], data["fileInfos"]
    compiled = dict(zip(names, infos))
    require(len(compiled) == len(names) == len(infos), "Duplicate or incomplete compiler evidence")
    for name, source in {ROUTE: HANDLER, **generated}.items():
        require(quick_app.fixture.regular(project / name) == source, f"Changed generated input: {name}")
        info = compiled.get(prefix + str(name))
        require(info is not None, f"Missing compiled input: {name}")
        version = info.get("version") if isinstance(info, dict) else info
        require(version == hashlib.sha256(source).hexdigest(), f"Stale compiled input: {name}")
