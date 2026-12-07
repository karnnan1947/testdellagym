import { patch } from "@web/core/utils/patch";
import { TicketScreen } from "@point_of_sale/app/screens/ticket_screen/ticket_screen";
import { AlertDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { _t } from "@web/core/l10n/translation";

/**
 * Per-counter Pro-Rata Membership Refund in POS (`pos.config.gym_pro_rata_refund`):
 *  - Only touches gym membership / PT / class lines (`is_gym_membership === true`).
 *  - Café / retail items on the same order continue using their standard full refund amount.
 *  - Calls the server to compute the exact unused pro-rata amount (same formula as back-office
 *    Pro-Rata Refund) and blocks refunding already-cancelled, expired, or 0-unused-day plans.
 */
patch(TicketScreen.prototype, {
    async onDoRefund() {
        if (!this.pos.config.gym_pro_rata_refund) {
            return await super.onDoRefund(...arguments);
        }
        const order = this.getSelectedOrder();
        let autoPreparedDetail = null;
        if (order && this._doesOrderHaveSoleItem(order)) {
            const soleLine = order.getOrderlines()[0];
            const detailBefore = soleLine ? this.getToRefundDetail(soleLine) : null;
            const wasZero = detailBefore && detailBefore.qty === 0;
            if (!this._prepareAutoRefundOnOrder(order)) {
                return;
            }
            if (wasZero && detailBefore.qty > 0) {
                autoPreparedDetail = detailBefore;
            }
        }
        if (!order || !this.getHasItemsToRefund()) {
            return;
        }
        const partner = order.getPartner();
        const details = this._getRefundableDetails(partner, order);
        const gymDetails = details.filter(
            (d) =>
                d.line?.product_id?.is_gym_membership === true &&
                typeof d.line.id === "number" &&
                d.qty > 0
        );
        if (!gymDetails.length) {
            return await super.onDoRefund(...arguments);
        }

        let preview;
        try {
            preview = await this.pos.data.call("pos.order", "get_gym_pos_refund_preview", [
                gymDetails.map((d) => ({ orig_line_id: d.line.id, qty: d.qty })),
            ]);
        } catch (error) {
            if (autoPreparedDetail) {
                autoPreparedDetail.qty = 0;
            }
            this.dialog.add(AlertDialog, {
                title: _t("Pro-Rata Refund Error"),
                body:
                    error?.data?.message ||
                    error?.message ||
                    _t("Could not calculate the pro-rata membership refund. Please try again."),
            });
            return;
        }

        if (preview?.error) {
            if (autoPreparedDetail) {
                autoPreparedDetail.qty = 0;
            }
            this.dialog.add(AlertDialog, {
                title: _t("Pro-Rata Refund Not Allowed"),
                body: preview.error,
            });
            return;
        }

        this._gymProRataByLineId = preview?.lines || {};
        try {
            return await super.onDoRefund(...arguments);
        } finally {
            this._gymProRataByLineId = null;
        }
    },

    getRefundLinesDetails(refundDetail, destinationOrder) {
        const vals = super.getRefundLinesDetails(...arguments);
        const info = this._gymProRataByLineId?.[String(refundDetail.line?.id)];
        if (info) {
            vals.price_unit = info.price_unit;
            vals.discount = 0;
            vals.price_type = "manual";
            if (info.note) {
                vals.customer_note = info.note;
            }
        }
        return vals;
    },
});
