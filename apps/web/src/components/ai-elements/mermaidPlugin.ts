import type { DiagramPlugin } from "@streamdown/mermaid";

type MermaidConfig = Parameters<DiagramPlugin["getMermaid"]>[0];

let loading: Promise<DiagramPlugin> | undefined;

// Mermaid is large and most chats draw no diagram, so it loads with the first one. A failed
// load is forgotten, so the next diagram, or Try again, asks for it again.
function loadUpstream(): Promise<DiagramPlugin> {
  loading ??= import("@streamdown/mermaid")
    .then((module) => module.mermaid)
    .catch((error: unknown) => {
      loading = undefined;
      throw error;
    });
  return loading;
}

export const mermaid: DiagramPlugin = {
  name: "mermaid",
  type: "diagram",
  language: "mermaid",
  getMermaid(initial) {
    let config: MermaidConfig = initial;
    return {
      initialize(next) {
        config = { ...config, ...next };
      },
      async render(id, source) {
        const upstream = await loadUpstream();
        const result = await upstream.getMermaid(config).render(id, source);
        // Mermaid's sanitizer emits HTML void tags such as <br> in SVG labels.
        // Serialize the sanitized DOM as XML so PNG's image decoder accepts it.
        const container = document.createElement("div");
        container.innerHTML = result.svg;
        return {
          ...result,
          svg: new XMLSerializer().serializeToString(container.firstElementChild!),
        };
      },
    };
  },
};
