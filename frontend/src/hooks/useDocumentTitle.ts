import { useEffect } from "react";

/** What the tab says on any page that is not looking at one session. */
export const DEFAULT_DOCUMENT_TITLE = "Augentia";

/**
 * Keep the browser tab's title on `title` while the calling component is
 * mounted, and put the default back when it unmounts.
 *
 * A tab strip only shows a few characters, so the title is the bare session
 * name with no product suffix. null (still loading, or nothing to show yet)
 * leaves the default in place rather than flashing an empty tab.
 */
export function useDocumentTitle(title: string | null): void {
  useEffect(() => {
    document.title = title ?? DEFAULT_DOCUMENT_TITLE;
    // Leaving a console must not strand the previous session's name in the
    // tab. Runs on every change too, which only rewrites the same default
    // before the new title lands in the same commit.
    return () => {
      document.title = DEFAULT_DOCUMENT_TITLE;
    };
  }, [title]);
}
