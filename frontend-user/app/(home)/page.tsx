"use client";

import "./stockex-landing.css";
import LandingPageNew from "@/components/landing/landing-page-new";
import { SignupClosedGuard } from "@/components/branding/SignupClosedGuard";

export default function HomePage() {
  // On an owner's domain with sign-ups off, the home page is the login page.
  return (
    <SignupClosedGuard>
      <LandingPageNew />
    </SignupClosedGuard>
  );
}
