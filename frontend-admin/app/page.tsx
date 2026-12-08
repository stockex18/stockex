import { redirect } from "next/navigation";

// Rendered per request: prerendered, the "/" → "/dashboard" redirect was served
// from Next's cache as a 307 with no Location header, so admin.<domain>/ stayed
// blank (seen on the move to stockex.live, 8 Dec).
export const dynamic = "force-dynamic";

export default function Index() {
  redirect("/dashboard");
}
