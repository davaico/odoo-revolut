import { registry } from "@web/core/registry";
import * as Chrome from "@point_of_sale/../tests/tours/utils/chrome_util";
import * as PaymentScreen from "@point_of_sale/../tests/tours/utils/payment_screen_util";
import * as ProductScreen from "@point_of_sale/../tests/tours/utils/product_screen_util";
import * as ReceiptScreen from "@pos_revolut/../tests/tours/receipt_screen_util";

registry.category("web_tour.tours").add("pos_revolut_refresh_preserves_provisional_coupon", {
    steps: () => [
        Chrome.startPoS(),
        ProductScreen.addOrderline("Desk Pad"),
        ProductScreen.clickPartnerButton(),
        ProductScreen.clickCustomer("First Purchase Customer"),
        ProductScreen.customerIsSelected("First Purchase Customer"),
        {
            trigger: "article.product",
            async run() {
                const pos = window.posmodel;
                const order = pos.get_order();
                const program = pos.models["loyalty.program"].find(
                    (item) => item.name === "First purchase loyalty"
                );
                await pos.orderUpdateLoyaltyPrograms();
                const { coupon_id } = Object.values(order.uiState.couponPointChanges).find(
                    (change) => change.program_id === program.id
                );
                const coupon = pos.models["loyalty.card"].get(coupon_id);
                if (!coupon || coupon.id >= 0) {
                    throw new Error("Native POS did not create a provisional loyalty coupon");
                }
                if (order._applyReward(program.reward_ids[0], coupon.id) !== true) {
                    throw new Error("Native POS did not apply the first-purchase reward");
                }
                await pos.syncAllOrders({ orders: [order], force: true, throw: true });
                const saved = pos.models["pos.order"].getBy("uuid", order.uuid);
                const rewardLine = saved._get_reward_lines()[0];
                if (rewardLine.coupon_id !== coupon) {
                    throw new Error("Native draft sync dropped the provisional loyalty coupon");
                }
                const method = pos.config.payment_method_ids.find(
                    (item) => item.use_payment_terminal === "revolut"
                );
                for (let attempt = 0; attempt < 2; attempt++) {
                    await method.payment_terminal._refreshAuthorizedOrder(saved);
                    if (saved._get_reward_lines()[0].coupon_id !== coupon) {
                        throw new Error("Revolut reload dropped the provisional loyalty coupon");
                    }
                }
                if (!saved.getLoyaltyPoints().some(({ points }) => points.spent === 10)) {
                    throw new Error("Native POS no longer sees the redeemed loyalty points");
                }
            },
        },
        ProductScreen.clickPayButton(),
        PaymentScreen.clickPaymentMethod("Revolut"),
        ReceiptScreen.isShown(),
        ReceiptScreen.paymentLineContains("Revolut", "11.11"),
    ].flat(),
});
