"use client";

import { Suspense } from "react";
import { SeoView } from "@/components/Seo";
import { Shell } from "@/components/Shell";

export default function SeoEnginePage() {
  return (
    <Shell>
      <Suspense>
        <SeoView />
      </Suspense>
    </Shell>
  );
}
