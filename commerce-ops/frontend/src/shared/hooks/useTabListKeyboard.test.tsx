import { useState } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useTabListKeyboard } from "./useTabListKeyboard";
const values = ["one", "two", "three"] as const;
function Fixture({ asyncSwap = false }: { asyncSwap?: boolean }) {
  const [value, setValue] = useState<(typeof values)[number]>("one");
  const [phase, setPhase] = useState<"ready" | "loading" | "failed">("ready");
  const tabs = useTabListKeyboard(values, value, (next) => { setValue(next); if (asyncSwap) setPhase("loading"); }, phase === "loading");
  return <>
    {phase === "ready" && <div role="tablist" id={tabs.tabListId} onKeyDown={tabs.onKeyDown}>{values.map((item) => <div className="tab-group" key={item}><button role="tab" data-tab-value={item} tabIndex={tabs.tabIndex(item)} aria-selected={item === value}>{item}</button><button type="button" aria-label={`action ${item}`}>Action</button></div>)}</div>}
    {asyncSwap && phase === "loading" && <><button type="button" onClick={() => setPhase("ready")}>Finish load</button><button type="button" onClick={() => setPhase("failed")}>Fail load</button></>}
    {asyncSwap && phase === "failed" && <button type="button" onClick={() => setPhase("ready")}>Restore tabs</button>}
  </>;
}
describe("useTabListKeyboard", () => {
  it("moves with arrows and supports Home and End across nested wrappers", async () => {
    render(<Fixture/>);
    const one = screen.getByRole("tab", { name: "one" }); one.focus(); fireEvent.keyDown(one, { key: "ArrowRight" });
    await waitFor(() => expect(screen.getByRole("tab", { name: "two" })).toHaveFocus());
    expect(screen.getByRole("tab", { name: "two" })).toHaveAttribute("tabindex", "0");
    fireEvent.keyDown(screen.getByRole("tab", { name: "two" }), { key: "End" });
    await waitFor(() => expect(screen.getByRole("tab", { name: "three" })).toHaveFocus());
  });

  it("restores focus to the selected tab after an async tablist remount", async () => {
    render(<Fixture asyncSwap/>);
    const one = screen.getByRole("tab", { name: "one" }); one.focus(); fireEvent.keyDown(one, { key: "ArrowRight" });
    expect(screen.queryByRole("tablist")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Finish load" }));
    await waitFor(() => expect(screen.getByRole("tab", { name: "two" })).toHaveFocus());
  });

  it("clears a deferred focus request after the async load fails", async () => {
    render(<Fixture asyncSwap/>);
    const one = screen.getByRole("tab", { name: "one" }); one.focus(); fireEvent.keyDown(one, { key: "ArrowRight" });
    fireEvent.click(screen.getByRole("button", { name: "Fail load" }));
    fireEvent.click(screen.getByRole("button", { name: "Restore tabs" }));
    const two = await screen.findByRole("tab", { name: "two" });
    expect(two).toHaveAttribute("aria-selected", "true");
    expect(two).not.toHaveFocus();
  });

  it("does not retain a focus request when the tab component unmounts", async () => {
    const first = render(<Fixture asyncSwap/>);
    const one = screen.getByRole("tab", { name: "one" }); one.focus(); fireEvent.keyDown(one, { key: "ArrowRight" });
    first.unmount();
    render(<Fixture/>);
    const twoAfterMount = screen.getByRole("tab", { name: "two" });
    expect(twoAfterMount).toHaveAttribute("aria-selected", "false");
    expect(screen.getByRole("tab", { name: "one" })).not.toHaveFocus();
  });
});
