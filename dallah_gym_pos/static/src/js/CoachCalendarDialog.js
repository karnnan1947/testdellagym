import { Component, onWillStart, proxy, useProps, t } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";
import { usePos } from "@point_of_sale/app/hooks/pos_hook";
import { _t } from "@web/core/l10n/translation";

const { DateTime } = luxon;

/**
 * Coach x time-slot matrix opened by the "View" button of the PT section of GymCheckoutModal.
 *
 * - Package Availability: is the coach free at that hour for the WHOLE PT package
 *   (start date -> end date, N sessions)? Same rule as the server-side slot check.
 * - Day Calendar: who is booked with whom on a given day.
 *
 * Clicking a free cell resolves with {coachId, slotHour, branchId, mode} and closes the dialog.
 * One RPC loads every coach of the branch; search / shift / "available only" filters run locally.
 */
export class CoachCalendarDialog extends Component {
    static template = "dallah_gym_pos.CoachCalendarDialog";
    static components = { Dialog };
    props = useProps({
        branches: t.array(),
        branchId: t.any().optional(false),
        branchLocked: t.boolean().optional(false),
        startDate: t.string(),
        endDate: t.any().optional(false),
        totalSessions: t.number().optional(1),
        coachId: t.any().optional(false),
        slotHour: t.any().optional(false),
        getPayload: t.function(),
        close: t.function(),
    });

    setup() {
        this.pos = usePos();
        this.state = proxy({
            mode: "package",
            branchId: this.props.branchId || this.props.branches[0]?.id || false,
            date: this.props.startDate || DateTime.now().toISODate(),
            search: "",
            shift: "all",
            availableOnly: false,
            data: null,
            loading: false,
            error: "",
        });
        this.requestId = 0;
        onWillStart(() => this.load());
    }

    async load() {
        const requestId = ++this.requestId;
        this.state.loading = true;
        this.state.error = "";
        try {
            const data = await this.pos.data.call(
                "gym.membership.service",
                "get_branch_coaches_schedule",
                [
                    this.state.branchId || false,
                    this.props.startDate,
                    this.props.totalSessions || 1,
                    this.props.endDate || false,
                    this.state.mode === "day" ? this.state.date : false,
                ]
            );
            if (requestId === this.requestId) {
                this.state.data = data;
            }
        } catch (error) {
            if (requestId === this.requestId) {
                this.state.data = null;
                this.state.error =
                    error?.data?.message || error?.message || _t("Could not load the coach schedule.");
            }
        } finally {
            if (requestId === this.requestId) {
                this.state.loading = false;
            }
        }
    }

    // ------------------------------------------------------------------
    // Toolbar
    // ------------------------------------------------------------------
    setMode(mode) {
        if (this.state.mode !== mode) {
            this.state.mode = mode;
            this.load();
        }
    }

    onBranchChange(ev) {
        this.state.branchId = parseInt(ev.target.value) || false;
        this.load();
    }

    onDateChange(ev) {
        if (ev.target.value) {
            this.state.date = ev.target.value;
            this.load();
        }
    }

    shiftDay(days) {
        this.state.date = DateTime.fromISO(this.state.date).plus({ days }).toISODate();
        this.load();
    }

    goToday() {
        this.state.date = DateTime.now().toISODate();
        this.load();
    }

    onSearchInput(ev) {
        this.state.search = ev.target.value || "";
    }

    setShift(shift) {
        this.state.shift = shift;
    }

    toggleAvailableOnly(ev) {
        this.state.availableOnly = ev.target.checked;
    }

    // ------------------------------------------------------------------
    // Matrix
    // ------------------------------------------------------------------
    get isDayMode() {
        return this.state.mode === "day";
    }

    get dayLabel() {
        const day = DateTime.fromISO(this.state.date);
        return day.isValid ? day.toFormat("cccc, dd LLL yyyy") : this.state.date;
    }

    get columns() {
        const hours = this.state.data?.hours || { morning: [], evening: [] };
        if (this.state.shift === "morning") {
            return hours.morning;
        }
        if (this.state.shift === "evening") {
            return hours.evening;
        }
        return [...hours.morning, ...hours.evening];
    }

    get rows() {
        const visible = new Set(this.columns.map((c) => c.hour));
        const query = this.state.search.trim().toLowerCase();
        const rows = [];
        for (const row of this.state.data?.rows || []) {
            if (query && !(row.coach_name || "").toLowerCase().includes(query)) {
                continue;
            }
            const cells = row.cells.filter((cell) => visible.has(cell.hour));
            const freeCount = cells.filter((cell) => this.isFree(cell)).length;
            if (this.state.availableOnly && !freeCount) {
                continue;
            }
            rows.push({ ...row, cells, freeCount });
        }
        return rows;
    }

    get totalCoaches() {
        return this.state.data?.rows?.length || 0;
    }

    isFree(cell) {
        return cell.on_shift && !cell.booked;
    }

    isSelected(row, cell) {
        return row.coach_id === this.props.coachId && cell.hour === this.props.slotHour;
    }

    cellClass(row, cell) {
        if (this.isFree(cell)) {
            return this.isSelected(row, cell) ? "btn-primary" : "btn-outline-success";
        }
        if (cell.booked) {
            return `o_gym_cal_booked o_gym_cal_state_${cell.state || "booked"}`;
        }
        return "o_gym_cal_off";
    }

    cellTitle(row, cell) {
        if (this.isFree(cell)) {
            return _t("%(coach)s is free at %(slot)s - click to select", {
                coach: row.coach_name,
                slot: cell.label,
            });
        }
        if (cell.booked) {
            return `${cell.label}: ${cell.conflict_note || _t("Booked")}`;
        }
        return _t("%(slot)s: off shift", { slot: cell.label });
    }

    bookedLabel(cell) {
        if (this.isDayMode) {
            return cell.member_name || _t("Booked");
        }
        return cell.conflict_count ? _t("%s day(s)", cell.conflict_count) : _t("Unavailable");
    }

    selectCell(row, cell) {
        if (!this.isFree(cell)) {
            return;
        }
        this.props.getPayload({
            coachId: row.coach_id,
            slotHour: cell.hour,
            branchId: this.state.branchId,
            mode: this.state.mode,
        });
        this.props.close();
    }
}
