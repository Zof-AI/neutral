import { describe, expect, it } from "vitest";
import { NOT_SHARED, roomPresence, roomRowDecoration } from "./roomPresence";
import { looksSecret } from "./secretPaths";

describe("looksSecret", () => {
  it("matches secret-looking files anywhere in the tree, as the room's git does", () => {
    for (const path of [
      ".env",
      "api/.env.local",
      "secrets/dummy.key",
      ".ssh/id_rsa",
      "CREDENTIALS",
    ]) {
      expect(looksSecret(path)).toBe(true);
    }
    for (const path of ["calc.py", "env.py", "x.pem.txt", "docs/keys.md"]) {
      expect(looksSecret(path)).toBe(false);
    }
  });
});

describe("roomRowDecoration", () => {
  const none = roomPresence(undefined, null, null);

  it("marks a secret-looking file as not shared with the room's agents", () => {
    expect(roomRowDecoration(none, { path: ".env", kind: "file" })).toEqual(NOT_SHARED);
    expect(roomRowDecoration(none, { path: "calc.py", kind: "file" })).toBeNull();
    expect(roomRowDecoration(none, { path: "secrets/", kind: "directory" })).toBeNull();
  });
});
