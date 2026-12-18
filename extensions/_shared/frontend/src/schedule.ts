export type Mode = "off" | "hourly" | "daily" | "weekly" | "monthly" | "custom";

export interface Schedule {
  mode: Mode;
  hour: number;
  minute: number;
  days: number[]; // 0 = Sonntag ... 6 = Samstag
  dayOfMonth: number;
  cron: string;
}

export const DAY_SHORT = ["So", "Mo", "Di", "Mi", "Do", "Fr", "Sa"];
export const DAY_LONG = ["Sonntag", "Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag"];
export const WEEK_ORDER = [1, 2, 3, 4, 5, 6, 0];

export const pad = (n: number) => String(n).padStart(2, "0");
const isInt = (s: string) => /^\d+$/.test(s);

export function parseCron(cron: string | null | undefined): Schedule {
  const base: Schedule = { mode: "daily", hour: 3, minute: 0, days: [0], dayOfMonth: 1, cron: cron ?? "" };
  if (!cron || !cron.trim()) return { ...base, mode: "off" };
  const p = cron.trim().split(/\s+/);
  if (p.length !== 5) return { ...base, mode: "custom" };
  const [mi, h, dom, mon, dow] = p;
  if (!isInt(mi) || mon !== "*") return { ...base, mode: "custom" };
  const minute = Number(mi);
  if (h === "*" && dom === "*" && dow === "*") return { ...base, mode: "hourly", minute };
  if (!isInt(h)) return { ...base, mode: "custom" };
  const hour = Number(h);
  if (dom === "*" && dow === "*") return { ...base, mode: "daily", hour, minute };
  if (dom === "*" && /^[0-7](,[0-7])*$/.test(dow)) {
    const days = [...new Set(dow.split(",").map((d) => Number(d) % 7))].sort();
    return { ...base, mode: days.length === 7 ? "daily" : "weekly", hour, minute, days };
  }
  if (isInt(dom) && dow === "*") return { ...base, mode: "monthly", hour, minute, dayOfMonth: Number(dom) };
  return { ...base, mode: "custom" };
}

export function toCron(s: Schedule): string {
  switch (s.mode) {
    case "off": return "";
    case "hourly": return `${s.minute} * * * *`;
    case "daily": return `${s.minute} ${s.hour} * * *`;
    case "weekly": return `${s.minute} ${s.hour} * * ${(s.days.length ? s.days : [0]).slice().sort().join(",")}`;
    case "monthly": return `${s.minute} ${s.hour} ${s.dayOfMonth} * *`;
    default: return s.cron;
  }
}

export function describeSchedule(cron: string | null | undefined, offLabel = "Manuell"): string {
  const s = parseCron(cron);
  const time = `${pad(s.hour)}:${pad(s.minute)}`;
  switch (s.mode) {
    case "off": return offLabel;
    case "hourly": return s.minute === 0 ? "Stündlich zur vollen Stunde" : `Stündlich um :${pad(s.minute)}`;
    case "daily": return `Täglich um ${time}`;
    case "weekly": {
      const ordered = WEEK_ORDER.filter((d) => s.days.includes(d));
      if (ordered.join() === "1,2,3,4,5") return `Werktags um ${time}`;
      if (ordered.join() === "6,0") return `Am Wochenende um ${time}`;
      if (ordered.length === 1) return `Jeden ${DAY_LONG[ordered[0]]} um ${time}`;
      return `${ordered.map((d) => DAY_SHORT[d]).join(", ")} um ${time}`;
    }
    case "monthly": return `Monatlich am ${s.dayOfMonth}. um ${time}`;
    default: return `Eigener Zeitplan (${cron})`;
  }
}
