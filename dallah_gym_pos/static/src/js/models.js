import { patch } from "@web/core/utils/patch";
import { PosOrder } from "@point_of_sale/app/models/pos_order";

const { DateTime } = luxon;

/**
 * Same rule as gym.membership._end_date_for(): start + duration - 1 day.
 */
export function computeGymEndDate(product, startDate) {
    const value = product.membership_duration_val || 0;
    const unit = product.membership_duration_unit || "months";
    const start = typeof startDate === "string" ? DateTime.fromISO(startDate) : startDate;
    if (!value || !start?.isValid) {
        return start;
    }
    return start.plus({ [unit]: value }).minus({ days: 1 });
}

patch(PosOrder.prototype, {
    /** True only if at least one cart line is a gym membership / PT / class product. */
    hasMembershipOrPtProduct() {
        return this.getOrderlines().some((line) => line.product_id?.is_gym_membership === true);
    },
    getGymLines() {
        return this.getOrderlines().filter((line) => line.product_id?.is_gym_membership === true);
    },
    getGymPtLines() {
        return this.getGymLines().filter((line) =>
            ["pt", "class"].includes(line.product_id.membership_type)
        );
    },
});
