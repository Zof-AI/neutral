import { latePart } from "@/components/latePart";

/** The full-screen graph, loaded when first opened: its drawing library is large. */
export const WorkflowGraphOverlay = latePart(
  () => import("./WorkflowStepsGraph").then((m) => m.WorkflowGraphOverlay),
  { name: "the graph", loading: null, onClose: ({ onClose }) => onClose },
);
