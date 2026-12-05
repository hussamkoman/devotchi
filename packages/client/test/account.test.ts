import { PassThrough } from "node:stream";
import { describe, expect, it } from "vitest";
import { readLine, type PromptIo } from "../src/commands/account.js";
import { UsageError } from "../src/errors.js";

function pipeIo(): { io: PromptIo; input: PassThrough } {
  const input = new PassThrough();
  const io = { input, output: new PassThrough() } as unknown as PromptIo;
  return { io, input };
}

describe("readLine from a pipe", () => {
  it("reads the email and the password from one chunk", async () => {
    const { io, input } = pipeIo();
    input.end("me@x.org\nsecret\n");
    expect(await readLine("Email: ", io, false)).toBe("me@x.org");
    expect(await readLine("Password: ", io, true)).toBe("secret");
  });

  it("waits for a line written later and fails once the pipe ends", async () => {
    const { io, input } = pipeIo();
    const email = readLine("Email: ", io, false);
    input.write("me@x.org\n");
    expect(await email).toBe("me@x.org");
    input.end();
    await expect(readLine("Password: ", io, true)).rejects.toThrow(UsageError);
  });
});
