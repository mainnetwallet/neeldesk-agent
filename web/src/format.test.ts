import { age, clock, fixed, pct, price, sign, signed, stat, isStale } from "./format";

describe("format", () => {
  it("never shows a missing number as zero", () => {
    expect(fixed(null)).toBe("—");
    expect(signed(undefined)).toBe("—");
    expect(price("abc")).toBe("—");
    expect(pct(null)).toBe("n/a");
  });
  it("signs and colours money", () => {
    expect(signed("12.3456", 2)).toBe("+12.35");
    expect(signed("-0.5", 2)).toBe("−0.50");
    expect(signed("0", 2)).toBe("0.00");
    expect(sign("-1")).toBe("down");
    expect(sign("1")).toBe("up");
    expect(sign("0")).toBe("dim");
  });
  it("statistics read n/a below 30 trades and always show the sample size", () => {
    expect(stat(1.5, 29)).toBe("n/a (n=29)");
    expect(stat(null, 100)).toBe("n/a (n=100)");
    expect(stat(1.5, 30)).toBe("1.50 (n=30)");
  });
  it("price precision follows size", () => {
    expect(price(104625.5)).toBe("104,625.50");
    expect(price(0.0123)).toBe("0.01230");
  });
  it("ages and staleness", () => {
    expect(age(Date.now() - 5000)).toMatch(/^[45]s$|^5s$/);
    expect(age(null)).toBe("—");
    expect(isStale(null)).toBe(true);
    expect(isStale(3)).toBe(false);
    expect(isStale(30)).toBe(true);
  });
  it("uses the display time zone, storage stays UTC", () => {
    const t = Date.UTC(2026, 0, 1, 0, 0, 0);
    expect(clock(t, "Asia/Dhaka")).toBe("06:00:00");
    expect(clock(t, "UTC")).toBe("00:00:00");
    expect(clock(t, "Not/AZone")).toBe("00:00:00"); // a bad zone falls back to UTC instead of crashing
  });
});
