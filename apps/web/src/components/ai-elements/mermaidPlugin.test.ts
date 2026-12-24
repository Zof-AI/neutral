import { expect, it, vi } from "vitest";
import { mermaid } from "./mermaidPlugin";

const upstream = vi.hoisted(() => ({
  getMermaid: vi.fn(),
  render: vi.fn(),
  initialize: vi.fn(),
}));

const library = vi.hoisted(() => ({ missing: false }));

vi.mock("@streamdown/mermaid", () => ({
  get mermaid() {
    if (library.missing) throw new TypeError("Failed to fetch dynamically imported module");
    return { getMermaid: upstream.getMermaid };
  },
}));

// First, while the library hasn't loaded yet: once it has, it isn't asked for again.
it("asks for the diagram library again after it failed to load", async () => {
  upstream.getMermaid.mockReturnValue({ render: upstream.render });
  upstream.render.mockResolvedValue({ svg: "<svg></svg>" });
  const instance = mermaid.getMermaid();

  library.missing = true;
  await expect(instance.render("diagram", "flowchart LR")).rejects.toThrow("Failed to fetch");
  library.missing = false;
  await expect(instance.render("diagram", "flowchart LR")).resolves.toHaveProperty("svg");
});

it("keeps sanitized HTML labels valid XML while preserving the Mermaid render contract", async () => {
  const bindFunctions = vi.fn();
  upstream.getMermaid.mockReturnValue({
    render: upstream.render,
    initialize: upstream.initialize,
  });
  upstream.render.mockResolvedValue({
    svg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"><foreignObject><div><p>Client<br>Second line &amp; 日本語</p></div></foreignObject></svg>',
    bindFunctions,
  });

  const config = { theme: "dark" } as const;
  const instance = mermaid.getMermaid(config);
  const source = 'flowchart LR\n  A["Client<br/>Second line & 日本語"]';
  const result = await instance.render("diagram", source);
  expect(upstream.getMermaid).toHaveBeenCalledWith(config);
  expect(upstream.render).toHaveBeenCalledWith("diagram", source);
  expect(result).toMatchObject({ bindFunctions });

  const svg = new DOMParser().parseFromString(result.svg, "image/svg+xml");
  expect(svg.querySelector("parsererror")).toBeNull();
  expect(svg.documentElement.getAttribute("viewBox")).toBe("0 0 100 50");
  expect(svg.querySelector("br")?.namespaceURI).toBe("http://www.w3.org/1999/xhtml");
  expect(svg.querySelector("p")?.textContent).toBe("ClientSecond line & 日本語");
});

it("draws with settings given after the diagram library was asked for", async () => {
  upstream.getMermaid.mockReturnValue({ render: upstream.render });
  upstream.render.mockResolvedValue({ svg: "<svg></svg>" });

  const instance = mermaid.getMermaid({ theme: "dark" });
  instance.initialize({ fontSize: 20 });
  await instance.render("diagram", "flowchart LR");

  expect(upstream.getMermaid).toHaveBeenLastCalledWith({ theme: "dark", fontSize: 20 });
});
