"use client";

import { useEffect } from "react";

/** Old address of the editor: now the dashboard of the site. Reads the URL in the browser only (no Suspense bailout). */
export default function CmsEditRedirect() {
  useEffect(() => {
    const app = new URLSearchParams(window.location.search).get("app");
    window.location.replace(app ? `/cms/?app=${encodeURIComponent(app)}` : "/cms/");
  }, []);
  return null;
}
