import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { SectionPage } from "@/components/section-page";

export const metadata: Metadata = { title: "Engine bay · tools" };

// Engine bay: Floor 3. The engine (analysis tools) is built by another team and drops in through the ERI.
export default function EngineBayPage() {
  return (
    <SectionPage
      sectionId="engine_bay"
      after={
        <Card className="mt-6">
          <CardHeader>
            <CardTitle className="text-base">Tool registry</CardTitle>
            <CardDescription>Import tools by digest, read their contract tests, publish and retire them (M-09).</CardDescription>
          </CardHeader>
          <CardContent>
            <Link href="/tools" className="text-sm text-primary hover:underline">
              Open the tool registry
            </Link>
          </CardContent>
        </Card>
      }
    />
  );
}
