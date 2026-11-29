import { patch } from "@web/core/utils/patch";
import { _t } from "@web/core/l10n/translation";
import { download } from "@web/core/network/download";
import { PosTicketPrinterPlugin } from "@point_of_sale/app/plugins/pos_ticket_printer_plugin";
import { PrintPopup } from "@point_of_sale/app/components/popups/print_popup/print_popup";
import OrderPaymentValidation from "@point_of_sale/app/utils/order_payment_validation";

/**
 * Dallah Gym prints the A4 receipt (report dallah_gym_pos.report_gym_receipt) instead of the
 * standard POS ticket, for every receipt print of a paid order: the Print button after payment,
 * re-prints from the Orders list, and auto-print. The pre-payment "Bill" keeps the standard
 * ticket, because the order has no server record yet.
 *
 * The A4 receipt is rendered on the server, so it needs the order to be synced (numeric id).
 * When it is not (offline), the standard ticket is printed as a fallback.
 */
function gymReceiptUrl(orderId) {
    return `/report/pdf/dallah_gym_pos.report_gym_receipt/${orderId}`;
}

function downloadGymReceipt(orderId) {
    // Same mechanism as the back-office Print menu: fetches the PDF and saves it under its
    // report name ("Gym Receipt - <order>.pdf"). Works without a click right before it.
    return download({
        url: "/report/download",
        data: {
            data: JSON.stringify([gymReceiptUrl(orderId), "qweb-pdf"]),
            context: JSON.stringify({}),
        },
    });
}

function openGymReceipt(orderId) {
    // Opened in a new tab, where the browser's PDF viewer has a Print button.
    const win = window.open(gymReceiptUrl(orderId), "_blank");
    if (!win) {
        // Pop-up blocked (e.g. auto-print, not triggered by a click): download it instead.
        return downloadGymReceipt(orderId);
    }
}

function isServerOrder(order) {
    return Boolean(order) && Number.isInteger(order.id) && order.state !== "draft";
}

patch(PosTicketPrinterPlugin.prototype, {
    async printOrderReceipt(options = {}) {
        const { order, printBillActionTriggered = false } = options;
        if (printBillActionTriggered || !isServerOrder(order)) {
            return super.printOrderReceipt(...arguments);
        }
        openGymReceipt(order.id);
        await this.markReceiptAsPrinted(order);
        return { successful: true };
    },
});

patch(PrintPopup.prototype, {
    // A single entry: the popup prints it straight away and closes, so the Print button
    // opens the A4 receipt without asking Full / Simplified / Gift.
    get printList() {
        if (!isServerOrder(this.order)) {
            return super.printList;
        }
        return [
            {
                label: _t("A4 Receipt"),
                method: () => this.doFullPrint.call(),
                status: this.doFullPrint.status,
                icon: "print",
                isPrimary: true,
            },
        ];
    },
});

patch(OrderPaymentValidation.prototype, {
    // With "Invoice" ticked, the standard flow downloads the invoice PDF, and only when the
    // POS setting "Download invoice" is on. Dallah Gym always hands out the A4 gym receipt
    // (which carries the invoice number) for invoiced orders: pos.order's
    // action_invoice_download_pdf is overridden server-side to return it.
    shouldDownloadInvoice() {
        return false;
    },

    async afterOrderValidation() {
        const result = await super.afterOrderValidation(...arguments);
        const order = this.order;
        if (
            this.pos.config.canInvoice &&
            order.isToInvoice() &&
            order.raw.account_move &&
            isServerOrder(order) &&
            !order.nb_print // auto-print already opened the A4 receipt
        ) {
            try {
                // Server side: makes sure the official invoice PDF is generated and attached.
                await this.pos.data.call("pos.order", "action_invoice_download_pdf", [order.id]);
                // Not via doAction: the POS opens act_url in a pop-up, which the browser blocks
                // here (no click right before it). Download it instead.
                await downloadGymReceipt(order.id);
            } catch (error) {
                console.error("Dallah Gym: could not download the A4 receipt", error);
            }
        }
        return result;
    },
});
