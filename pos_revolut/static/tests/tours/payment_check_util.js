import * as Dialog from "@point_of_sale/../tests/generic_helpers/dialog_util";

export function interruptedCheck(message, { captured = false } = {}) {
    let originalNow;
    return [
        {
            content: "An interrupted status read keeps checking the existing payment until the foreground limit",
            trigger: ".payment-screen .electronic_status:contains('Still checking with Revolut')" +
                (captured ? ":contains('Payment received — verifying payment details')" : ""),
            run() {
                originalNow = Date.now;
                Date.now = () => originalNow() + 60001;
            },
        },
        {
            trigger: `.modal:contains('${message}')`,
            run() {
                Date.now = originalNow;
            },
        },
        Dialog.confirm(),
    ];
}
