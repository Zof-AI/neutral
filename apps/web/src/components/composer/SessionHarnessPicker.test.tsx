import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  chooseSettingValue,
  expectSetting,
  registeredPaletteCommands,
} from "@/test/paletteCommands";
import type * as SectionSettingsModule from "./composerSectionSettings";
import { SessionHarnessPicker } from "./SessionHarnessPicker";

// Records each render of the ⌘K settings, so a picker without a source can prove it never mounts them.
const settingsRenders = vi.hoisted(() => ({ count: 0 }));
vi.mock("./composerSectionSettings", async (importOriginal) => {
  const original = await importOriginal<typeof SectionSettingsModule>();
  return {
    ...original,
    ComposerPaletteSettings: (props: ComponentProps<typeof original.ComposerPaletteSettings>) => {
      settingsRenders.count += 1;
      return original.ComposerPaletteSettings(props);
    },
  };
});

const OPTIONS = [
  { id: "opus", displayName: "Opus" },
  { id: "sonnet", displayName: "Sonnet" },
];
const initialState = useChatStore.getState();

afterEach(() => {
  cleanup();
  conversationRegistry.clear();
  vi.restoreAllMocks();
  useChatStore.setState(initialState, true);
  usePaletteCommandsStore.setState({ groups: {} });
  settingsRenders.count = 0;
});

/** The open session's picker, as ChatPage's composer renders it, with `quick_pick_palette` on. */
function renderOpenSessionPicker(paletteSettingsSource?: string) {
  return render(openSessionPicker(paletteSettingsSource));
}

function openSessionPicker(paletteSettingsSource?: string) {
  return (
    <CapabilitiesProvider
      info={{ ...FALLBACK_SERVER_INFO, features: { quick_pick_palette: true } }}
    >
      <TooltipProvider>
        <SessionHarnessPicker
          busy={false}
          busyRef={{ current: false }}
          setBusy={() => {}}
          agentName={null}
          harnessLabel="Claude Code"
          showModels
          showEffort
          effortLevels={["low", "high"]}
          modelPickerKind="claude"
          supportsModelReset={false}
          codexModelOptions={OPTIONS}
          modelLabelOptions={OPTIONS}
          modelLabelHostId={null}
          costRoutingEligible
          modelPickWakesSession={false}
          disabled={false}
          paletteSettingsSource={paletteSettingsSource}
        />
      </TooltipProvider>
    </CapabilitiesProvider>
  );
}

/** Markup without React's generated ids, which count every `useId` call in the tree. */
const markup = (element: HTMLElement) => element.innerHTML.replace(/:r[0-9a-z]+:/g, ":id:");

it("without a ⌘K source, mounts none of the settings and renders the same picker", () => {
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  const { container, unmount } = renderOpenSessionPicker();
  const withoutSource = markup(container);
  expect(settingsRenders.count).toBe(0);
  expect(registeredPaletteCommands()).toEqual([]);
  unmount();

  // The settings render nothing themselves, so a source changes no markup either.
  const withSource = renderOpenSessionPicker("composer:active");
  expect(settingsRenders.count).toBeGreaterThan(0);
  expect(markup(withSource.container)).toBe(withoutSource);
});

it("keeps the same picker when a new chat's draft becomes a session and gains a ⌘K source", () => {
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  const { container, rerender } = renderOpenSessionPicker();
  const picker = container.firstElementChild;
  expect(picker).not.toBeNull();
  rerender(openSessionPicker("composer:active"));
  expect(settingsRenders.count).toBeGreaterThan(0);
  // A remount would replace the picker's nodes and drop its open menu and focus.
  expect(container.firstElementChild).toBe(picker);
});

it("with a ⌘K source, offers Model and Reasoning Effort that change the session as the menu does", async () => {
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  const store = useChatStore.getState();
  const setModel = vi.spyOn(store, "setModel").mockResolvedValue();
  const setEffort = vi.spyOn(store, "setEffort").mockResolvedValue();
  const setCostControlMode = vi.spyOn(store, "setCostControlMode").mockResolvedValue();
  renderOpenSessionPicker("composer:active");

  const model = expectSetting(registeredPaletteCommands(), "Model", {
    current: "Opus",
    choices: ["Smart Routing", "Opus", "Sonnet"],
  });
  await act(async () => chooseSettingValue(model, "Sonnet"));
  await waitFor(() =>
    expect(setModel).toHaveBeenCalledWith("sonnet", { expectConfirmation: true }),
  );
  await act(async () => chooseSettingValue(model, "Smart Routing"));
  await waitFor(() => expect(setCostControlMode).toHaveBeenCalledWith("on"));

  const effort = expectSetting(registeredPaletteCommands(), "Reasoning Effort", {
    choices: ["Low", "High"],
  });
  await act(async () => chooseSettingValue(effort, "High"));
  await waitFor(() => expect(setEffort).toHaveBeenCalledWith("high"));
});

it("shows and changes the given session, not the active conversation", async () => {
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  conversationRegistry.acquire("cell").setState({
    sessionHarness: "claude-native",
    llmModel: "sonnet",
    costControlModeOverride: "on",
  });
  const store = useChatStore.getState();
  const setModel = vi.spyOn(store, "setModel").mockResolvedValue();
  const setEffort = vi.spyOn(store, "setEffort").mockResolvedValue();
  const setCostControlMode = vi.spyOn(store, "setCostControlMode").mockResolvedValue();
  render(
    <TooltipProvider>
      <SessionHarnessPicker
        sessionId="cell"
        busy={false}
        busyRef={{ current: false }}
        setBusy={() => {}}
        agentName={null}
        harnessLabel="Claude Code"
        showModels
        showEffort
        effortLevels={["low", "high"]}
        modelPickerKind="claude"
        supportsModelReset={false}
        codexModelOptions={OPTIONS}
        modelLabelOptions={OPTIONS}
        modelLabelHostId={null}
        costRoutingEligible
        modelPickWakesSession={false}
        disabled={false}
      />
    </TooltipProvider>,
  );
  const openMenu = () => {
    fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-agent-edit"));
  };

  expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Smart Routing");
  openMenu();
  fireEvent.click(screen.getByTestId("composer-agent-model-opus"));
  // Picking a model with routing on also turns this session's routing off.
  await waitFor(() => expect(setCostControlMode).toHaveBeenCalledWith("off", "cell"));
  expect(setModel).toHaveBeenCalledWith("opus", { expectConfirmation: true, sessionId: "cell" });

  act(() => conversationRegistry.peek("cell")!.setState({ costControlModeOverride: null }));
  expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Sonnet");
  openMenu();
  fireEvent.click(screen.getByTestId("composer-agent-effort-high"));
  await waitFor(() => expect(setEffort).toHaveBeenCalledWith("high", "cell"));
});

it("marks models served by the harness vendor's own hosted provider", () => {
  useChatStore.setState({ conversationId: "active", sessionHarness: "opencode-native" });
  const options = [
    { id: "opencode/free-model", displayName: "opencode/free-model", providerID: "opencode" },
    {
      id: "zof-neutral/team-model",
      displayName: "zof-neutral/team-model",
      providerID: "zof-neutral",
    },
  ];
  render(
    <TooltipProvider>
      <SessionHarnessPicker
        busy={false}
        busyRef={{ current: false }}
        setBusy={() => {}}
        agentName={null}
        harnessLabel="OpenCode"
        showModels
        showEffort={false}
        effortLevels={[]}
        modelPickerKind="opencode"
        supportsModelReset
        codexModelOptions={options}
        modelLabelOptions={options}
        modelLabelHostId={null}
        costRoutingEligible={false}
        modelPickWakesSession={false}
        disabled={false}
      />
    </TooltipProvider>,
  );
  fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
  fireEvent.click(screen.getByTestId("composer-agent-edit"));

  expect(screen.getByTestId("composer-agent-model-opencode/free-model")).toHaveTextContent(
    "Hosted by OpenCode",
  );
  expect(screen.getByTestId("composer-agent-model-zof-neutral/team-model")).not.toHaveTextContent(
    "Hosted by",
  );
});

const roomAgent = (key: string, name: string, isDefault: boolean) => ({
  key,
  name,
  harness: isDefault ? "codex-native" : "claude-native",
  status: "idle" as const,
  isDefault,
  addedByName: "Leila Arden",
  removable: !isDefault,
  canHandOff: false,
  handedOff: false,
});

function roomPicker(props: Partial<ComponentProps<typeof SessionHarnessPicker>>) {
  const agents = [roomAgent("codex", "Codex", true), roomAgent("menu", "Menu finisher", false)];
  return (
    <TooltipProvider>
      <SessionHarnessPicker
        busy={false}
        busyRef={{ current: false }}
        setBusy={() => {}}
        agentName={null}
        harnessLabel="Codex"
        showModels
        showEffort={false}
        effortLevels={[]}
        modelPickerKind="claude"
        supportsModelReset={false}
        codexModelOptions={OPTIONS}
        modelLabelOptions={OPTIONS}
        modelLabelHostId={null}
        costRoutingEligible={false}
        modelPickWakesSession={false}
        disabled={false}
        room={{ agents, recipient: agents[1]!, onPick: () => {} }}
        {...props}
      />
    </TooltipProvider>
  );
}

it("lets someone who can't change the session still pick who a message goes to", async () => {
  render(roomPicker({ disabled: true }));
  const trigger = screen.getByTestId("composer-config-gear");
  expect(trigger).toHaveTextContent("Menu finisher");
  expect(trigger).toBeEnabled();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  expect(await screen.findAllByRole("menuitemradio")).toHaveLength(2);
  // The room's own agent's model stays its owner's to change.
  expect(screen.queryByTestId("composer-agent-edit")).toBeNull();
});

it("opens on the room's agents from the keyboard shortcut, with the model one row further", async () => {
  const view = render(roomPicker({ openNonce: 0 }));
  view.rerender(roomPicker({ openNonce: 1 }));
  expect(await screen.findAllByRole("menuitemradio")).toHaveLength(2);
  expect(screen.getByTestId("composer-agent-edit")).toBeInTheDocument();
  expect(screen.queryByTestId("composer-agent-config-menu")).toBeNull();
});

it("drops the model row once the room's own agent has switched to another agent", async () => {
  const own = { ...roomAgent("codex", "Codex", true), handedOff: true, handedTo: "menu" };
  const successor = { ...roomAgent("menu", "Menu finisher", false), takesUntagged: true };
  render(
    roomPicker({ room: { agents: [own, successor], recipient: successor, onPick: () => {} } }),
  );
  fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
  expect(await screen.findAllByRole("menuitemradio")).toHaveLength(2);
  // Its model belongs to an agent that takes no more work.
  expect(screen.queryByTestId("composer-agent-edit")).toBeNull();
});
