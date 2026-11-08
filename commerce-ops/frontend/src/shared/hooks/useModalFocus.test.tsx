import { useRef, useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useModalFocus } from "./useModalFocus";

function Fixture({ busy = false }: { busy?: boolean }) {
  const [open, setOpen] = useState(false);
  const dialog = useRef<HTMLElement>(null);
  useModalFocus(open, dialog, () => setOpen(false), busy);
  return <><button onClick={() => setOpen(true)}>Open</button>{open && <section role="dialog" aria-modal="true" tabIndex={-1} ref={dialog}><button>First</button><button>Last</button></section>}</>;
}

describe("useModalFocus", () => {
  it("focuses dialog, traps Tab, closes with Escape, and restores trigger focus", () => {
    render(<Fixture/>);
    const trigger = screen.getByRole("button", { name: "Open" });
    trigger.focus(); fireEvent.click(trigger);
    const dialog = screen.getByRole("dialog"); const first = screen.getByRole("button", { name: "First" }); const last = screen.getByRole("button", { name: "Last" });
    expect(dialog).toHaveFocus();
    last.focus(); fireEvent.keyDown(last, { key: "Tab" }); expect(first).toHaveFocus();
    first.focus(); fireEvent.keyDown(first, { key: "Tab", shiftKey: true }); expect(last).toHaveFocus();
    fireEvent.keyDown(dialog, { key: "Escape" }); expect(screen.queryByRole("dialog")).toBeNull(); expect(trigger).toHaveFocus();
  });
  it("does not let Escape close a busy confirmation", () => {
    render(<Fixture busy/>); fireEvent.click(screen.getByRole("button", { name: "Open" }));
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" }); expect(screen.getByRole("dialog")).toBeTruthy();
  });
});
