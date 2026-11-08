import { useState } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useTabListKeyboard } from "./useTabListKeyboard";
const values = ["one", "two", "three"] as const;
function Fixture() { const [value, setValue] = useState<(typeof values)[number]>("one"); const tabs = useTabListKeyboard(values, value, setValue); return <div role="tablist" onKeyDown={tabs.onKeyDown}>{values.map((item) => <div className="tab-group" key={item}><button key={item} role="tab" data-tab-value={item} tabIndex={tabs.tabIndex(item)} aria-selected={item === value}>{item}</button><button type="button" aria-label={`action ${item}`}>Action</button></div>)}</div>; }
describe("useTabListKeyboard", () => { it("moves with arrows and supports Home and End", async () => { render(<Fixture/>); const one = screen.getByRole("tab", { name: "one" }); one.focus(); fireEvent.keyDown(one, { key: "ArrowRight" }); await waitFor(() => expect(screen.getByRole("tab", { name: "two" })).toHaveFocus()); expect(screen.getByRole("tab", { name: "two" })).toHaveAttribute("tabindex", "0"); fireEvent.keyDown(screen.getByRole("tab", { name: "two" }), { key: "End" }); await waitFor(() => expect(screen.getByRole("tab", { name: "three" })).toHaveFocus()); }); });
