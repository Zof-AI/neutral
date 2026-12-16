"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { resolveWrapperPath } = require("../src/wrapper");

describe("isaac binary resolution", () => {
  it("prefers PATH, then well-known locations, and fails closed", () => {
    assert.equal(
      resolveWrapperPath({
        whichWrapper: () => "/from/path/isaac",
        isExecutableFile: (value) => value === "/from/path/isaac",
        candidatePaths: () => ["/usr/local/bin/isaac"],
      }),
      "/from/path/isaac",
    );
    assert.equal(
      resolveWrapperPath({
        whichWrapper: () => null,
        isExecutableFile: (value) => value === "/usr/local/bin/isaac",
        candidatePaths: () => ["/usr/local/bin/isaac"],
      }),
      "/usr/local/bin/isaac",
    );
    assert.equal(
      resolveWrapperPath({
        whichWrapper: () => null,
        isExecutableFile: () => false,
        candidatePaths: () => ["/usr/local/bin/isaac"],
      }),
      null,
    );
  });
});
