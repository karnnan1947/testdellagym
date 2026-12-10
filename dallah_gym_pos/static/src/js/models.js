import { patch } from "@web/core/utils/patch";
import { PosOrder } from "@point_of_sale/app/models/pos_order";
import { _t } from "@web/core/l10n/translation";

const { DateTime } = luxon;

/**
 * Returns { title, body } error if the order's member fails gender validation, else null.
 */
export function getGymGenderError(pos, order) {
    const partner = order?.getPartner?.();
    if (!partner) {
        return {
            title: _t("Member required"),
            body: _t("Please select the member (customer) before selling a membership or PT package."),
        };
    }
    if (!partner.gender) {
        return {
            title: _t("Gender required"),
            body: _t("Please select Gender (Male or Female) on the customer profile before selling a membership or PT package."),
        };
    }
    const counterBranch = pos.config.gym_branch_id;
    const policy =
        counterBranch?.allowed_gender && counterBranch.allowed_gender !== "all"
            ? counterBranch.allowed_gender
            : counterBranch?.is_ladies_branch
                ? "female"
                : "all";
    if (policy === "female" && partner.gender !== "female") {
        return {
            title: _t("Ladies branch only"),
            body: _t("Only female members can enroll at a Ladies branch."),
        };
    }
    if (policy === "male" && partner.gender !== "male") {
        return {
            title: _t("Men's branch only"),
            body: _t("Only male members can enroll at a Men's branch."),
        };
    }
    return null;
}

/**
 * Normalize a Luxon DateTime, ISO timestamp string, or YYYY-MM-DD string to YYYY-MM-DD (or "").
 */
export function toIsoDateStr(value) {
    if (!value) {
        return "";
    }
    if (typeof value.toISODate === "function") {
        return value.toISODate() || "";
    }
    const str = String(value);
    const match = str.match(/^(\d{4}-\d{2}-\d{2})/);
    return match ? match[1] : "";
}

/**
 * Same rule as gym.membership._end_date_for(): start + duration - 1 day.
 */
export function computeGymEndDate(product, startDate) {
    const value = product.membership_duration_val || 0;
    const unit = product.membership_duration_unit || "months";
    const iso = toIsoDateStr(startDate);
    const start = iso ? DateTime.fromISO(iso) : startDate;
    if (!value || !start?.isValid) {
        return start;
    }
    return start.plus({ [unit]: value }).minus({ days: 1 });
}

patch(PosOrder.prototype, {
    /** True only if at least one positive non-refund cart line is a gym membership / PT / class product. */
    hasMembershipOrPtProduct() {
        return this.getGymLines().length > 0;
    },
    getGymLines() {
        return this.getOrderlines().filter(
            (line) =>
                line.product_id?.is_gym_membership === true &&
                line.qty > 0 &&
                !line.refunded_orderline_id
        );
    },
    getGymPtLines() {
        return this.getGymLines().filter((line) =>
            ["pt", "class"].includes(line.product_id.membership_type)
        );
    },
});
