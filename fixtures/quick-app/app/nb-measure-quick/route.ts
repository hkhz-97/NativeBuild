import { version } from "./version";

export const dynamic = "force-static";

export function GET() {
  return new Response(version);
}
