import { PageScroll } from "@/components/PageScroll";
import { ZofTestsSection } from "@/components/zof/ZofTestsSection";

export function TestsPage() {
  return (
    <PageScroll>
      <div className="mx-auto w-full max-w-5xl px-4 py-8">
        <ZofTestsSection placement="page" />
      </div>
    </PageScroll>
  );
}
