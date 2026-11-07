import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "../../src/api/types";

/**
 * Sending, from the composer's side: a send never overtakes the settings it
 * should run under, and what was typed is never lost to a refusal.
 */

const get = vi.fn();
const post = vi.fn();
const postForm = vi.fn();
const patch = vi.fn();
const pushed: string[] = [];

vi.mock("../../src/api/client", () => {
  class ApiError extends Error {
    status: number;
    code: string;
    constructor(message: string, status: number, code = "") {
      super(message);
      this.status = status;
      this.code = code || String(status);
    }
  }
  return {
    ApiError,
    api: {
      get: (...a: unknown[]) => get(...a),
      post: (...a: unknown[]) => post(...a),
      postForm: (...a: unknown[]) => postForm(...a),
      patch: (...a: unknown[]) => patch(...a),
      delete: vi.fn(),
    },
  };
});
vi.mock("../../src/store/toast", () => ({
  useToasts: { getState: () => ({ push: (msg: string) => pushed.push(msg) }) },
}));

const conv = (over: Partial<Conversation> = {}): Conversation =>
  ({
    id: "c1",
    title: "t",
    source: "web",
    is_archived: false,
    folder_id: null,
    folder_path: [],
    position: 0,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    gen_settings: {
      n_images: 1, reflection_rounds: 1, continuous_rounds: 1,
      continuous_phrase_id: null, sticky_refs: false, quality: "mid", auto_library: "off",
    },
    ...over,
  }) as Conversation;

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

const tick = () => new Promise((r) => setTimeout(r, 0));

async function fresh() {
  vi.resetModules();
  const client = await import("../../src/api/client");
  const { useChat, refreshedList } = await import("../../src/store/chat");
  const { useSettings } = await import("../../src/store/settings");
  const { useDrafts } = await import("../../src/store/drafts");
  useChat.setState({ convMeta: { c1: conv() }, conversations: [conv()] });
  useSettings.getState().point("c1");
  return { ApiError: client.ApiError, useChat, useSettings, useDrafts, refreshedList };
}

beforeEach(() => {
  for (const f of [get, post, postForm, patch]) f.mockReset();
  pushed.length = 0;
});

describe("a send and the settings before it", () => {
  it("waits until every settings write queued before it has landed", async () => {
    const { useChat, useSettings } = await fresh();
    const first = deferred<Conversation>();
    patch.mockReturnValueOnce(first.promise);
    patch.mockResolvedValue(conv());
    for (const n of [2, 3, 4]) useSettings.getState().apply({ reflectionRounds: n });
    postForm.mockResolvedValueOnce({ messages: [] });

    const sending = useChat.getState().sendMessage("c1", "go", []);
    await tick();
    expect(postForm).not.toHaveBeenCalled();

    first.resolve(conv());
    await sending;
    expect(patch).toHaveBeenCalledTimes(3);
    expect(postForm).toHaveBeenCalledTimes(1);
    expect(postForm.mock.invocationCallOrder[0]).toBeGreaterThan(patch.mock.invocationCallOrder[2]);
  });
});

describe("a send the server turns away", () => {
  for (const [label, status, code] of [
    ["busy", 409, "busy"],
    ["a file it will not take", 400, ""],
  ] as const) {
    it(`hands the words and files back (${label})`, async () => {
      const { ApiError, useChat, useDrafts } = await fresh();
      const file = new File(["x"], "a.heic", { type: "image/heic" });
      postForm.mockRejectedValueOnce(new ApiError("no", status, code));
      await useChat.getState().sendMessage("c1", "画一张", [file]);
      expect((useChat.getState().messages.c1 ?? []).filter((m) => m.local)).toEqual([]);
      expect(useDrafts.getState().takeBack("c1")).toEqual({ text: "画一张", files: [file] });
      expect(useDrafts.getState().takeBack("c1")).toBeUndefined();
      expect(pushed.length).toBe(1);
    });
  }

  it("keeps two refusals in a row, oldest first", async () => {
    const { ApiError, useChat, useDrafts } = await fresh();
    postForm.mockRejectedValue(new ApiError("busy", 409, "busy"));
    await useChat.getState().sendMessage("c1", "one", []);
    await useChat.getState().sendMessage("c1", "two", []);
    expect(useDrafts.getState().takeBack("c1")?.text).toBe("one\ntwo");
  });
});

describe("making a conversation", () => {
  it("says so when it fails, and throws so the caller can put the message back", async () => {
    const { ApiError, useChat } = await fresh();
    post.mockRejectedValueOnce(new ApiError("server down", 503));
    await expect(useChat.getState().createConversation()).rejects.toThrow("server down");
    expect(pushed).toEqual(["server down"]);
  });
});

describe("the conversation list after a refresh", () => {
  const at = (id: string, minute: number) =>
    conv({ id, updated_at: `2026-01-01T00:${String(minute).padStart(2, "0")}:00Z` });

  it("keeps the pages loaded further down", async () => {
    const { refreshedList } = await fresh();
    const held = [at("a", 50), at("b", 40), at("c", 30), at("d", 20)];
    const page = [at("a", 50), at("b", 40)];
    expect(refreshedList(held, page, true, []).map((c) => c.id)).toEqual(["a", "b", "c", "d"]);
  });

  it("lets go of what left the stretch the page covers", async () => {
    const { refreshedList } = await fresh();
    const held = [at("a", 50), at("x", 45), at("b", 40), at("c", 30)];
    const page = [at("a", 50), at("b", 40)];
    expect(refreshedList(held, page, true, []).map((c) => c.id)).toEqual(["a", "b", "c"]);
  });

  it("is the page alone when the page is everything", async () => {
    const { refreshedList } = await fresh();
    const held = [at("a", 50), at("gone", 10)];
    expect(refreshedList(held, [at("a", 50)], false, []).map((c) => c.id)).toEqual(["a"]);
  });

  it("keeps a conversation made after the listing was asked for", async () => {
    const { refreshedList } = await fresh();
    const held = [at("new", 59), at("a", 50)];
    expect(refreshedList(held, [at("a", 50)], false, ["new"]).map((c) => c.id)).toEqual(["new", "a"]);
  });

  it("survives a refresh through the store", async () => {
    const { useChat } = await fresh();
    // newest first, as the server lists them
    const many = Array.from({ length: 80 }, (_, i) =>
      conv({ id: `k${i}`, updated_at: new Date(Date.UTC(2026, 0, 2) - i * 1000).toISOString() }),
    );
    useChat.setState({ conversations: many });
    get.mockResolvedValueOnce({ conversations: many.slice(0, 50), has_more: true, total: 120 });
    await useChat.getState().loadConversations();
    expect(useChat.getState().conversations.length).toBe(80);
  });
});
