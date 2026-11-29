import { registry } from "@web/core/registry";
import { InvalidNumberError } from "@web/views/fields/parsers";
import { FloatTimeField, floatTimeField } from "@web/views/fields/float_time/float_time_field";

/** Hour of day stored as a float (9.5 = 9:30) shown the way customers read it: 9:30 AM. */
export function formatClockTime(value) {
    if (value === false || value === null || value === undefined || !Number.isFinite(value)) {
        return "";
    }
    const total = Math.round(value * 60);
    const hours = Math.floor(total / 60) % 24;
    const minutes = total % 60;
    const suffix = hours < 12 ? "AM" : "PM";
    const h12 = hours % 12 || 12;
    return `${h12}:${String(minutes).padStart(2, "0")} ${suffix}`;
}

/** Accepts 9, 9am, 9 pm, 9:30 pm, 21:00, 21.5 (a bare number is a 24h hour). */
export function parseClockTime(text) {
    const value = (text || "").trim().toLowerCase();
    if (!value) {
        return false;
    }
    const match = value.match(/^(\d{1,2})(?:[:.](\d{1,2}))?\s*(a\.?m?\.?|p\.?m?\.?)?$/);
    if (!match) {
        throw new InvalidNumberError(`"${text}" is not a valid time`);
    }
    let hours = parseInt(match[1], 10);
    let minutes = match[2] ? parseInt(match[2].padEnd(2, "0").slice(0, 2), 10) : 0;
    if (match[2] && !value.includes(":")) {
        // "9.5" means nine and a half hours
        minutes = Math.round(parseFloat(`0.${match[2]}`) * 60);
    }
    const suffix = match[3] ? match[3][0] : "";
    if (suffix === "p" && hours < 12) {
        hours += 12;
    } else if (suffix === "a" && hours === 12) {
        hours = 0;
    }
    if (hours > 24 || minutes > 59 || (hours === 24 && minutes)) {
        throw new InvalidNumberError(`"${text}" is not a valid time`);
    }
    return hours + minutes / 60;
}

export class GymClockTimeField extends FloatTimeField {
    get formattedValue() {
        return this.value ? formatClockTime(this.value) : "";
    }
    parseValue(value) {
        return parseClockTime(value);
    }
    onValueChange() {}
    openPopover() {}
}

registry.category("fields").add("gym_clock_time", {
    ...floatTimeField,
    component: GymClockTimeField,
    displayName: "Clock time (AM/PM)",
    supportedOptions: [],
    extractProps: () => ({}),
});
