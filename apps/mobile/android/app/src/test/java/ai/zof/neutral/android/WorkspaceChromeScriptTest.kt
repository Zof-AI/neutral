package ai.zof.neutral.android

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class WorkspaceChromeScriptTest {
    /**
     * The rule must key on Zof Neutral's own embed root, not on the monolith-owned
     * workspace nav markup, and must win over it (fixed + full-inset + top layer).
     */
    @Test
    fun `css promotes the embed root to a full-viewport overlay`() {
        assertEquals(
            """
            .zof-neutral-app {
              position: fixed !important;
              inset: 0 !important;
              z-index: 2147483647 !important;
            }
            """.trimIndent(),
            WorkspaceChromeScript.css,
        )
    }

    /**
     * The script runs on every finished load, so re-running it on a document that
     * already carries the stylesheet must not stack duplicate `<style>` nodes.
     */
    @Test
    fun `source installs the stylesheet at most once per document`() {
        val source = WorkspaceChromeScript.source

        assertTrue(
            source.contains("""document.querySelector("style[data-zof-neutral-workspace-chrome]")"""),
        )
        assertTrue(source.contains("return;"))
        assertTrue(source.contains("document.documentElement.appendChild(style)"))
    }

    /**
     * The CSS reaches the page as a JSON-encoded string literal (see [jsString]), so
     * a quote or newline in it can't break out of the surrounding script.
     */
    @Test
    fun `source embeds the css as an escaped string literal`() {
        assertTrue(WorkspaceChromeScript.source.contains(jsString(WorkspaceChromeScript.css)))
        // trimIndent leaves real newlines in the CSS; they must be escaped, not raw.
        assertTrue(WorkspaceChromeScript.source.contains("\\n"))
    }
}
