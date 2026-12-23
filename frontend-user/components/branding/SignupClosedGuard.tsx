"use client";

import { useEffect, type ReactNode } from "react";
import { useRouter } from "next/navigation";
import { useSignupClosed } from "@/lib/branding-context";

/**
 * On an admin's / broker's own domain whose owner has new sign-ups
 * closed, the home and marketing pages (full of "Register" / "Try Demo"
 * buttons) are not shown: the visitor goes straight to /login (client
 * request, 23 Dec 2026). Everywhere else this renders its children as-is.
 */
export function SignupClosedGuard({ children }: { children: ReactNode }) {
  const closed = useSignupClosed();
  const router = useRouter();

  useEffect(() => {
    if (closed) router.replace("/login");
  }, [closed, router]);

  // Nothing flashes while the redirect happens.
  if (closed) return null;
  return <>{children}</>;
}
