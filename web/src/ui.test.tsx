import { render, screen } from "@testing-library/react";
import { Empty, ErrorBox, Panel, Spark } from "./components/ui";

describe("components", () => {
  it("a stale panel is greyed and shows its age", () => {
    const { container } = render(<Panel title="X" stale={42}>body</Panel>);
    expect(container.querySelector(".panel.stale")).toBeTruthy();
    expect(screen.getByTestId("stale-tag").textContent).toContain("42s");
  });
  it("a fresh panel is not marked stale", () => {
    const { container } = render(<Panel title="X" stale={2}>body</Panel>);
    expect(container.querySelector(".stale")).toBeNull();
  });
  it("no data at all is stale, and says so", () => {
    render(<Panel title="X" stale={999}>body</Panel>);
    expect(screen.getByTestId("stale-tag").textContent).toContain("no data");
  });
  it("empty and error states are announced", () => {
    render(<><Empty>nothing</Empty><ErrorBox>broken</ErrorBox></>);
    expect(screen.getByRole("alert").textContent).toBe("broken");
    expect(screen.getByTestId("empty").textContent).toBe("nothing");
  });
  it("a sparkline with no history draws a placeholder, not a line from nothing", () => {
    const { container } = render(<Spark values={[]} />);
    expect(container.querySelector("polyline")).toBeNull();
  });
});
