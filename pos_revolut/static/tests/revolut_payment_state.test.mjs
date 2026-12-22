import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import {
    ForegroundTimeout, RevolutPaymentState, isRevolut, isRevolutRefund, paymentActions, orderActions,
    paymentOutcome, paymentProgress, paymentResponseSuccessful, restorePaymentLine,
} from "../src/app/revolut_payment_state.js";

function deferred() {
    let resolve;
    let reject;
    const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
    return { promise, resolve, reject };
}

class ControlledClock {
    time = 0;
    waiting = [];

    now = () => this.time;

    wait = (duration) => new Promise((resolve) => {
        this.waiting.push({ at: this.time + duration, resolve });
    });

    before = (promise, deadline) => Promise.race([
        promise,
        this.wait(Math.max(0, deadline - this.time)).then(() => { throw new ForegroundTimeout(); }),
    ]);

    advance(duration) {
        this.time += duration;
        const due = this.waiting.filter(({ at }) => at <= this.time);
        this.waiting = this.waiting.filter(({ at }) => at > this.time);
        for (const timer of due) {
            timer.resolve();
        }
    }
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

const busyRejection = {
    start_rejected: "terminal_busy", dispatched: false,
    order_uuid: "order-1", payment_line_uuid: "line-1", previous_operation_id: false,
};

const snapshotRejection = {
    ...busyRejection, start_rejected: "snapshot_invalid",
    message: "Revolut cart quantity is unsupported. Correct the cart before starting payment.",
};

function fixture({ refund = false, call, chooseAllocation = async () => false,
    restoreRefundOriginals = async () => {},
    prepareRefund = async () => {},
    recoverPayment = async () => false,
    removeRecoveredPayment = async () => false,
    preparePayment = async () => ({status:"prepared", authorization_id:1, cart_version:1, tender_revision:1}),
    projectVerified = async () => {} } = {}) {
    const clock = new ControlledClock();
    const order = { uuid: "order-1", payment_ids: [], isRefund: refund,
        _isRefundOrder() { return this.isRefund; },
        state: "draft", currency: { decimal_places: 2 } };
    const line = {
        uuid: "line-1", amount: refund ? -12.34 : 12.34, pos_order_id: order,
        payment_method_id: { use_payment_terminal: "revolut" }, uiState: {},
        payment_status: "pending", transaction_id: false,
        get_payment_status() { return this.payment_status; },
        set_payment_status(status) { this.payment_status = status; },
        handle_payment_response(successful) {
            this.set_payment_status(paymentResponseSuccessful(this, successful) ? "done" : "retry");
        },
    };
    order.payment_ids.push(line);
    const calls = [];
    const errors = [];
    const preparationErrors = [];
    const preparationMessages = [];
    const adapter = {
        preparePayment,
        recoverPayment,
        removeRecoveredPayment,
        prepareRefund,
        async call(method, args) {
            calls.push({ method, args });
            return call?.(method, args, calls) ?? false;
        },
        financialSnapshot: () => ({ amount_total: 12.34 }),
        restoreRefundOriginals,
        chooseAllocation,
        setRefundAmount(payment, amount) { payment.amount = -amount; },
        discardRefund(payment) { order.payment_ids = order.payment_ids.filter((item) => item !== payment); },
        async setVerified(payment, result, restoration) {
            await projectVerified(payment, result, restoration);
            if (!restoration.isCurrent()) {
                return;
            }
            payment.transaction_id = result.payment_id;
            payment.payment_ref_no = result.order_id;
        },
        showError(payment, state) { errors.push(state); },
        showPreparationError(payment, reason, message) {
            preparationErrors.push(reason);
            preparationMessages.push(message);
        },
    };
    const state = new RevolutPaymentState({ adapter, clock, methodId: 7, sessionId: 8, currencyId: 9 });
    return { state, clock, order, line, calls, errors, preparationErrors, preparationMessages };
}

function savedRefund(options) {
    const context = fixture({ ...options, refund: true });
    context.order.id = 42;
    context.line.id = 43;
    context.line.payment_status = "waiting";
    return context;
}

const recoveredRefund = {
    operation_id: 20, state: "verified", payment_id: "refund-20", order_id: "refund-20",
    original_order_id: "sale-10", return_total_minor: 1003,
};

test("Validate recovers only the existing verified sale matching the saved native tender", async () => {
    const verified = {
        operation_id: 20, state: "verified", payment_id: "payment-20", order_id: "sale-20",
        authorization_id: 3, gross_amount_minor: 1234,
    };
    let reply;
    const { state, order, line, calls } = fixture({
        call() {
            if (reply instanceof Error) {
                throw reply;
            }
            return reply;
        },
    });
    order.id = 42;
    Object.assign(line, { id: 43, payment_status: "done",
        transaction_id: verified.payment_id, payment_ref_no: verified.order_id });
    for (reply of [
        new Error("offline"), false, { ...verified, state: "pending" },
        { ...verified, payment_id: "different-payment" }, { ...verified, order_id: "different-order" },
        { ...verified, gross_amount_minor: 1233 },
    ]) {
        await state.restoreSavedSale(order, line);
        assert.equal(orderActions(order).blocksCheckout, true);
        assert.equal(line.payment_status, "done");
        assert.equal(line.uiState.revolutSnapshot, undefined);
    }
    reply = verified;
    await state.restoreSavedSale(order, line);
    assert.equal(orderActions(order).blocksCheckout, false);
    assert.equal(paymentResponseSuccessful(line, true), true);
    assert.equal(line.uiState.revolutSnapshot, verified);
    assert.deepEqual(calls, Array.from({ length: 7 }, () => ({
        method: "revolut_find_payment", args: [[7], order.uuid, line.uuid],
    })));
});

test("Resume is available only for a safely rejected payment or refund outside discovery", () => {
    for (const refund of [false, true]) {
        for (const rejection of ["terminal_busy", "snapshot_invalid", "authority_required", false]) {
            const { line } = fixture({ refund });
            line.uiState.revolutUndispatched = true;
            line.uiState.revolutStartRejected = rejection;
            assert.equal(paymentActions(line).canResume, rejection !== false);
            line.uiState.revolutDiscovering = true;
            assert.equal(paymentActions(line).canResume, false);
            line.uiState.revolutDiscovering = false;
            line.transaction_id = "surviving-reference";
            assert.equal(paymentActions(line).canResume, false);
        }
    }
});

test("startup recovers a saved verified refund and its checked total without dispatch or polling", async () => {
    const projection = deferred();
    const { state, order, line, calls } = savedRefund({
        call: () => recoveredRefund,
        projectVerified: async () => {
            await projection.promise;
            // Native draft refresh can bring back a cash-rounded total.
            order.revolut_payable_target = -10.05;
        },
    });
    const recovery = state.restore(order, line);
    await tick();
    assert.equal(line.get_payment_status(), "retry");
    assert.equal(paymentActions(line).canDelete, false);
    projection.resolve();
    await recovery;
    assert.equal(line.get_payment_status(), "done");
    assert.equal(line.transaction_id, "refund-20");
    assert.equal(line.payment_ref_no, "refund-20");
    assert.equal(order.revolut_payable_target, -10.03);
    assert.equal(order.revolut_has_authority_exposure, true);
    assert.equal(paymentActions(line).blocksCheckout, false);
    assert.deepEqual(calls, [{ method: "revolut_find_refund", args: [[7], "order-1", "line-1"] }]);
});

const submittedRefund = {
    ...recoveredRefund, state: "pending", provider_state: "processing", submitted: true,
};

test("a submitted refund restores checkout references on acceptance without waiting for settlement", async () => {
    const { state, order, line, calls } = fixture({
        refund: true,
        chooseAllocation: async () => ({ operationId: 10, amount: 10.03 }),
        call(method) {
            if (method === "revolut_refund_sources") {
                return [{ operation_id: 10, remaining_minor: 1003 }];
            }
            return method === "revolut_start_refund" && submittedRefund;
        },
    });
    assert.equal(await state.request(order, line), true);
    assert.deepEqual(calls.map(({ method }) => method), [
        "revolut_find_refund", "revolut_refund_sources", "revolut_start_refund",
    ]);
    assert.equal(line.transaction_id, "refund-20");
    assert.equal(line.payment_ref_no, "refund-20");
    assert.equal(paymentOutcome(line), "submitted");
    assert.equal(line.get_payment_status(), "done");
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canEditAmount, false);
    assert.equal(orderActions(order).blocksCheckout, false);
    assert.equal(order.revolut_payable_target, -10.03);
});

test("reopening a submitted refund finds the same allocation and a later failure blocks draft checkout", async () => {
    let observation = { ...submittedRefund, local_outcome: "interrupted" };
    const { state, order, line, calls } = savedRefund({ call: () => observation });
    await state.restore(order, line);
    assert.equal(paymentOutcome(line), "submitted");
    assert.equal(line.get_payment_status(), "done");
    assert.equal(orderActions(order).blocksCheckout, false);
    observation = { ...submittedRefund, state: "failed", submitted: false };
    await state.restore(order, line);
    assert.equal(paymentOutcome(line), "failed");
    assert.equal(line.get_payment_status(), "retry");
    assert.equal(orderActions(order).blocksCheckout, true);
    state.remember(line, submittedRefund);
    assert.equal(paymentOutcome(line), "failed");
    assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_refund", "revolut_find_refund"]);
});

test("pending sales and refunds without server acceptance or references stay blocked", () => {
    for (const [refund, snapshot] of [
        [false, submittedRefund],
        [true, { ...submittedRefund, submitted: false }],
        [true, { ...submittedRefund, order_id: false }],
        [true, { ...submittedRefund, state: "unresolved" }],
    ]) {
        const { state, line, order } = fixture({ refund });
        state.remember(line, snapshot);
        line.uiState.revolutCheckoutRestored = true;
        assert.equal(paymentResponseSuccessful(line, true), false);
        assert.equal(orderActions(order).blocksCheckout, true);
    }
});

for (const outcome of ["pending", "unresolved", "failed"]) {
    test(`startup restores a saved ${outcome} refund without polling or replacing its allocation`, async () => {
        const { state, order, line, calls, errors } = savedRefund({
            call: () => ({ ...recoveredRefund, state: outcome }),
        });
        await state.restore(order, line);
        assert.equal(line.get_payment_status(), "retry");
        assert.equal(paymentOutcome(line), outcome);
        assert.equal(line.uuid, "line-1");
        assert.equal(order.uuid, "order-1");
        assert.equal(order.payment_ids[0], line);
        assert.equal(paymentActions(line).canDelete, outcome === "failed");
        assert.equal(paymentActions(line).canEditAmount, false);
        assert.equal(paymentActions(line).retrySafe, false);
        assert.equal(orderActions(order).blocksCheckout, true);
        assert.equal(orderActions(order).blocksAlternativeTender, outcome !== "failed");
        assert.equal(order.revolut_has_authority_exposure, undefined);
        assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_refund"]);
        assert.deepEqual(errors, []);
    });
}

for (const failure of ["offline", "timeout", "empty"]) {
    test(`startup ${failure} lookup preserves saved refund guards until a status check recovers it`, async () => {
        const lateLookup = deferred();
        let failing = true;
        const { state, clock, order, line, calls, errors } = savedRefund({
            call(method) {
                if (failing) {
                    if (failure === "offline") {
                        throw new Error("Offline or manager evidence unavailable");
                    }
                    return failure === "timeout" ? lateLookup.promise : false;
                }
                return method === "revolut_find_refund"
                    ? { ...recoveredRefund, state: "pending" } : recoveredRefund;
            },
        });
        line.payment_ref_no = "refund-20";
        const recovery = state.restore(order, line);
        if (failure === "timeout") {
            clock.advance(60000);
        }
        await recovery;
        assert.equal(line.get_payment_status(), "retry");
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(paymentActions(line).canEditAmount, false);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        assert.equal(orderActions(order).blocksCheckout, true);
        assert.equal(line.payment_ref_no, "refund-20");
        assert.equal(order.payment_ids[0], line);
        assert.deepEqual(errors, []);
        // A late lookup response does not mutate a timed-out recovery.
        lateLookup.resolve(recoveredRefund);
        await tick();
        assert.equal(line.get_payment_status(), "retry");
        failing = false;
        assert.equal(await state.request(order, line, { checkOnly: true }), true);
        line.handle_payment_response(true);
        assert.equal(line.get_payment_status(), "done");
        assert.equal(line.transaction_id, "refund-20");
        assert.deepEqual(calls.map(({ method }) => method), [
            "revolut_find_refund", "revolut_find_refund", "revolut_poll_refund",
        ]);
    });
}

test("a late startup observation cannot regress a foreground verified refund", async () => {
    const lookup = deferred();
    let finds = 0;
    const { state, order, line, calls } = savedRefund({
        call() { return ++finds === 1 ? lookup.promise : recoveredRefund; },
    });
    const recovery = state.restore(order, line);
    assert.equal(await state.request(order, line, { checkOnly: true }), true);
    line.handle_payment_response(true);
    lookup.resolve({ ...recoveredRefund, state: "pending", payment_id: false, return_total_minor: 1005 });
    await recovery;
    assert.equal(line.get_payment_status(), "done");
    assert.equal(line.transaction_id, "refund-20");
    assert.equal(paymentOutcome(line), "verified");
    assert.equal(order.revolut_payable_target, -10.03);
    assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_refund", "revolut_find_refund"]);
});

test("startup only looks up persisted draft refunds and still restores payment guards", async () => {
    for (const skipped of ["unsaved_order", "unsaved_line", "paid", "payment"]) {
        const { state, order, line, calls } = savedRefund();
        if (skipped === "unsaved_order") {
            order.id = "local-order";
        } else if (skipped === "unsaved_line") {
            line.id = "local-line";
        } else if (skipped === "paid") {
            order.state = "paid";
        } else {
            order.isRefund = false;
            line.amount = 12.34;
        }
        await state.restore(order, line);
        assert.equal(line.get_payment_status(), "retry");
        assert.equal(paymentActions(line).canDelete, false);
        assert.deepEqual(calls, []);
    }
});

test("local verified refund reload restores only a valid server-checked return total", () => {
    for (const total of [1003, 0, -1003, 10.03, "1003", undefined]) {
        const { line, order } = fixture({ refund: true });
        line.uiState.revolutSnapshot = { ...recoveredRefund, return_total_minor: total };
        line.payment_status = "done";
        restorePaymentLine(line);
        assert.equal(order.revolut_payable_target, total === 1003 ? -10.03 : undefined);
        assert.equal(line.get_payment_status(), "retry");
        assert.equal(orderActions(order).blocksCheckout, true);
    }
});

test("refund dispatch waits until its selected return allocation is saved", async () => {
    const saved = deferred();
    let amountAtSave;
    const { state, order, line, calls } = fixture({
        refund: true,
        chooseAllocation: async () => ({ operationId: 10, amount: 5 }),
        prepareRefund: async (returnOrder, payment) => {
            amountAtSave = payment.amount;
            await saved.promise;
            returnOrder.id = 42;
        },
        call(method) {
            if (method === "revolut_refund_sources") {
                return [{ operation_id: 10, remaining_minor: 1234 }];
            }
            if (method === "revolut_start_refund") {
                assert.equal(order.id, 42);
                return { operation_id: 20, state: "verified", payment_id: "refund-20", order_id: "refund-20" };
            }
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    assert.equal(amountAtSave, -5);
    assert.equal(calls.some(({ method }) => method === "revolut_start_refund"), false);
    assert.equal(line.uiState.revolutStarted, undefined);
    saved.resolve();
    assert.equal(await request, true);
    assert.equal(line.transaction_id, "refund-20");
});

test("a failed return save preserves completed allocations and permits an explicit safe retry", async () => {
    let failSave = true;
    const { state, order, line, calls, errors } = fixture({
        refund: true,
        chooseAllocation: async () => ({ operationId: 10, amount: 5 }),
        prepareRefund: async () => {
            if (failSave) {
                throw new Error("Reconnect and save the return before refunding.");
            }
        },
        call(method) {
            if (method === "revolut_refund_sources") {
                return [{ operation_id: 10, remaining_minor: 500 }];
            }
            if (method === "revolut_start_refund") {
                return { operation_id: 20, state: "verified", payment_id: "refund-20", order_id: "refund-20" };
            }
            return false;
        },
    });
    const completed = { ...line, uuid: "completed-line", amount: -7.34,
        payment_status: "done", transaction_id: "refund-19",
        uiState: { revolutSnapshot: { operation_id: 19, state: "verified" } } };
    order.payment_ids.unshift(completed);
    assert.equal(await state.request(order, line), false);
    assert.equal(calls.some(({ method }) => method === "revolut_start_refund"), false);
    assert.deepEqual(errors, ["snapshot_invalid"]);
    assert.equal(line.uiState.revolutUndispatched, true);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).canEditAmount, true);
    assert.equal(paymentActions(completed).canDelete, false);
    assert.equal(completed.transaction_id, "refund-19");
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    failSave = false;
    assert.equal(await state.request(order, line), true);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_refund").length, 1);
    assert.equal(order.payment_ids[0], completed);
});

test("cancelling while a return saves prevents a late refund dispatch", async () => {
    const saved = deferred();
    const { state, order, line, calls } = fixture({
        refund: true,
        chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
        prepareRefund: () => saved.promise,
        call(method) {
            if (method === "revolut_refund_sources") {
                return [{ operation_id: 10, remaining_minor: 1234 }];
            }
            if (method === "revolut_start_refund") {
                return { operation_id: 20, state: "verified", payment_id: "refund-20", order_id: "refund-20" };
            }
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    const cancel = state.cancel(order, line);
    saved.resolve();
    assert.equal(await request, false);
    assert.equal(await cancel, true);
    assert.equal(calls.some(({ method }) => method === "revolut_start_refund"), false);
    assert.equal(paymentActions(line).canDelete, true);
});

test("an invalid refund source snapshot exposes the server correction message without dispatching", async () => {
    const { state, order, line, calls, preparationErrors, preparationMessages } = fixture({
        refund: true,
        call(method) {
            if (method === "revolut_refund_sources") {
                throw { data: { message: snapshotRejection.message } };
            }
            return false;
        },
    });
    assert.equal(await state.request(order, line), false);
    assert.deepEqual(preparationErrors, ["sources"]);
    assert.deepEqual(preparationMessages, [snapshotRejection.message]);
    assert.deepEqual(order.payment_ids, []);
    assert.equal(calls.some(({ method }) => method.includes("revolut_start_")), false);
});

test("a definitive snapshot rejection leaves the same unpaid payment editable and removable", async () => {
    const { state, order, line, calls, errors } = fixture({
        call(method) {
            return method === "revolut_start_payment" ? snapshotRejection : false;
        },
    });
    assert.equal(await state.request(order, line), false);
    line.set_payment_status("retry");
    assert.equal(paymentOutcome(line), "snapshot_invalid");
    assert.deepEqual(errors, ["snapshot_invalid"]);
    assert.equal(line.uiState.revolutRejectionMessage, snapshotRejection.message);
    assert.equal(paymentActions(line).canEditAmount, true);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).retrySafe, true);
    assert.equal(orderActions(order).blocksAlternativeTender, false);
    assert.equal(paymentResponseSuccessful(line, true), false);
    assert.equal(line.transaction_id, false);
    assert.equal(line.uuid, "line-1");
    assert.equal(order.uuid, "order-1");
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

test("a definitive refund snapshot rejection releases its fresh allocation for correction and explicit resume", async () => {
    let rejected = true;
    const { state, order, line, calls, errors } = fixture({
        refund: true,
        chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
        call(method) {
            if (method === "revolut_refund_sources") {
                return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
            }
            if (method === "revolut_start_refund") {
                return rejected ? snapshotRejection : {
                    operation_id: 64, state: "verified", payment_id: "refund-64", order_id: "rev-64",
                };
            }
            return false;
        },
    });
    assert.equal(await state.request(order, line), false);
    line.set_payment_status("retry");
    assert.deepEqual(errors, ["snapshot_invalid"]);
    assert.equal(line.uiState.revolutOriginalOperationId, false);
    assert.equal(paymentActions(line).canEditAmount, true);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).retrySafe, true);
    restorePaymentLine(line);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    rejected = false;
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_refund").length, 1);
    const resumed = state.request(order, line);
    assert.equal(state.request(order, line), resumed);
    assert.equal(await resumed, true);
    assert.equal(line.transaction_id, "refund-64");
    assert.equal(line.payment_ref_no, "rev-64");
    assert.equal(line.uuid, "line-1");
    assert.equal(order.uuid, "order-1");
    assert.equal(calls.filter(({ method }) => method === "revolut_start_refund").length, 2);
});

test("a restored rejected refund stays guarded until read-only original restoration finishes", async () => {
    const originalRead = deferred();
    const { state, order, line, calls } = fixture({
        refund: true,
        restoreRefundOriginals: () => originalRead.promise,
    });
    Object.assign(line.uiState, {
        revolutUndispatched: true, revolutStartRejected: "snapshot_invalid",
        revolutLocalOutcome: "snapshot_invalid",
    });
    restorePaymentLine(line);
    const checking = state.screenRequest(order, line, async () => {
        const result = await state.request(order, line);
        line.set_payment_status("retry");
        return result;
    }, { checkOnly: true });
    await tick();
    const repeated = state.screenRequest(order, line, () => assert.fail("duplicate status check"));
    assert.equal(calls.length, 0);
    assert.equal(paymentActions(line).canEditAmount, false);
    assert.equal(line.uiState.revolutDiscovering, true);
    originalRead.resolve();
    assert.deepEqual(await Promise.all([checking, repeated]), [false, false]);
    assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_refund"]);
    assert.equal(paymentActions(line).canEditAmount, true);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(line.uiState.revolutDiscovering, false);
    assert.equal(paymentOutcome(line), "snapshot_invalid");
});

for (const refund of [false, true]) {
    for (const [reason, response] of [
        ["exception with snapshot wording", new Error(snapshotRejection.message)],
        ["missing response", false],
        ["different order", { ...snapshotRejection, order_uuid: "other-order" }],
        ["different payment line", { ...snapshotRejection, payment_line_uuid: "other-line" }],
        ["different predecessor", { ...snapshotRejection, previous_operation_id: 65 }],
        ["missing dispatch proof", { ...snapshotRejection, dispatched: undefined }],
        ["possible dispatch", { ...snapshotRejection, dispatched: true }],
        ["provider reference", { ...snapshotRejection, order_id: "rev-uncertain" }],
        ["refund reference", { ...snapshotRejection, refund_id: "refund-uncertain" }],
    ]) {
        test(`${refund ? "refund" : "payment"} ${reason} cannot establish a safe snapshot rejection`, async () => {
            const { state, order, line, calls } = fixture({
                refund,
                chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
                call(method) {
                    if (method === "revolut_refund_sources") {
                        return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
                    }
                    if (method.includes("revolut_start_")) {
                        if (response instanceof Error) {
                            throw response;
                        }
                        return response;
                    }
                    return false;
                },
            });
            assert.equal(await state.request(order, line), false);
            line.set_payment_status("retry");
            restorePaymentLine(line);
            assert.equal(await state.request(order, line, { checkOnly: true }), false);
            assert.equal(paymentActions(line).canDelete, false);
            assert.equal(paymentActions(line).canEditAmount, false);
            assert.equal(paymentActions(line).retrySafe, false);
            assert.equal(orderActions(order).blocksCheckout, true);
            assert.equal(orderActions(order).blocksAlternativeTender, true);
            assert.equal(calls.filter(({ method }) => method.includes("revolut_start_")).length, 1);
        });
    }
}

test("documented processing observations stay guarded until capture on the same attempt", async () => {
    const states = [
        "pending", "authentication_challenge", "authentication_verified",
        "authorisation_started", "authorisation_passed", "authorised", "capture_started", "captured",
    ];
    let observation = 0;
    const { state, clock, order, line, calls, errors } = fixture({
        call(method) {
            if (method === "revolut_start_payment" || method === "revolut_poll_payment") {
                if (method === "revolut_poll_payment") {
                    observation += 1;
                }
                return {
                    operation_id: 70, state: states[observation] === "captured" ? "verified" : "pending",
                    provider_state: states[observation], payment_id: "pay-70",
                    payment_intent_id: "intent-70", order_id: "rev-70", retry_safe: false,
                };
            }
            return false;
        },
    });
    const request = state.request(order, line);
    assert.equal(state.request(order, line), request);
    await tick();
    for (const providerState of states.slice(0, -1)) {
        assert.equal(line.uiState.revolutSnapshot.provider_state, providerState);
        assert.equal(line.get_payment_status(), "waitingCard");
        assert.equal(paymentResponseSuccessful(line, true), false);
        assert.equal(line.transaction_id, false);
        assert.equal(paymentActions(line).canEditAmount, false);
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(paymentActions(line).retrySafe, false);
        assert.equal(orderActions(order).blocksCheckout, true);
        clock.advance(1000);
        await tick();
    }
    assert.equal(await request, true);
    assert.equal(line.transaction_id, "pay-70");
    assert.equal(line.payment_ref_no, "rev-70");
    assert.equal(paymentResponseSuccessful(line, true), true);
    assert.deepEqual(errors, []);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
    assert.deepEqual(calls.filter(({ method }) => method === "revolut_poll_payment")
        .map(({ args }) => args.slice(1)), Array(7).fill([70, "order-1", "line-1"]));
});

for (const [processing, final] of [["declining", "declined"], ["failing", "failed"], ["cancelling", "cancelled"]]) {
    test(`early processing observes ${processing} before final ${final}`, async () => {
        let polls = 0;
        const { state, clock, order, line, calls, errors } = fixture({
            call(method) {
                if (method === "revolut_start_payment") {
                    return { operation_id: 71, state: "pending", provider_state: "authorisation_started" };
                }
                if (method === "revolut_poll_payment") {
                    return ++polls === 1
                        ? { operation_id: 71, state: "pending", provider_state: processing }
                        : { operation_id: 71, state: final, provider_state: final, retry_safe: true };
                }
                return false;
            },
        });
        const request = state.request(order, line);
        await tick();
        clock.advance(1000);
        await tick();
        assert.equal(line.uiState.revolutSnapshot.provider_state, processing);
        assert.equal(paymentActions(line).retrySafe, false);
        clock.advance(1000);
        assert.equal(await request, false);
        assert.equal(line.transaction_id, false);
        assert.equal(paymentActions(line).retrySafe, true);
        assert.equal(paymentResponseSuccessful(line, true), false);
        assert.deepEqual(errors, [final]);
        assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
    });


}

test("valid processing times out and a later check recovers capture without starting again", async () => {
    let captured = false;
    const { state, clock, order, line, calls, errors } = fixture({
        call(method) {
            if (method === "revolut_start_payment" || method === "revolut_poll_payment") {
                return {
                    operation_id: 72, state: captured ? "verified" : "pending",
                    provider_state: captured ? "captured" : "authentication_challenge",
                    payment_id: "pay-72", order_id: "rev-72",
                };
            }
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    clock.advance(60000);
    assert.equal(await request, false);
    assert.deepEqual(errors, ["timed_out"]);
    assert.equal(line.transaction_id, false);
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    assert.equal(calls.filter(({ method }) => method === "revolut_mark_timeout").length, 1);
    const recheck = state.request(order, line, { checkOnly: true });
    await tick();
    clock.advance(60000);
    assert.equal(await recheck, false);
    assert.deepEqual(errors, ["timed_out", "status_timed_out"]);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canEditAmount, false);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    captured = true;
    assert.equal(await state.request(order, line, { checkOnly: true }), true);
    assert.equal(line.transaction_id, "pay-72");
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

test("unresolved evidence stops foreground polling even with a prior documented processing state", async () => {
    const { state, clock, order, line, calls, errors } = fixture({
        call(method) {
            if (method === "revolut_start_payment") {
                return { operation_id: 73, state: "pending", provider_state: "authentication_verified" };
            }
            if (method === "revolut_poll_payment") {
                return { operation_id: 73, state: "unresolved", provider_state: "authentication_verified" };
            }
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    clock.advance(1000);
    assert.equal(await request, false);
    clock.advance(60000);
    await tick();
    assert.deepEqual(errors, ["unresolved"]);
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(paymentResponseSuccessful(line, true), false);
    assert.equal(calls.filter(({ method }) => method === "revolut_poll_payment").length, 1);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

test("definitive terminal-busy rejection leaves the same unpaid line removable", async () => {
    const { state, clock, order, line, calls, errors } = fixture({
        call(method) {
            return method === "revolut_start_payment" ? busyRejection : false;
        },
    });
    const request = state.request(order, line);
    await tick();
    clock.advance(60000);
    assert.equal(await request, false);
    line.set_payment_status("retry");
    assert.equal(paymentOutcome(line), "terminal_busy");
    assert.deepEqual(errors, ["terminal_busy"]);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).canEditAmount, true);
    assert.equal(paymentActions(line).retrySafe, true);
    assert.equal(orderActions(order).blocksAlternativeTender, false);
    assert.equal(paymentResponseSuccessful(line, true), false);
    assert.equal(line.transaction_id, false);
    assert.equal(line.uuid, "line-1");
    assert.equal(order.uuid, "order-1");
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

test("terminal-busy status checks stay read-only and explicit resume preserves restored identity", async () => {
    let busy = true;
    const { state, order, line, calls } = fixture({
        call(method) {
            if (method === "revolut_start_payment") {
                return busy ? busyRejection : {
                    operation_id: 60, state: "verified", payment_id: "pay-60", order_id: "rev-60",
                };
            }
            return false;
        },
    });
    const rejected = state.request(order, line);
    assert.equal(state.request(order, line), rejected);
    assert.equal(await rejected, false);
    line.set_payment_status("retry");
    restorePaymentLine(line);
    const restored = { ...line, uiState: structuredClone(line.uiState) };
    order.payment_ids = [restored];
    assert.equal(await state.request(order, restored, { checkOnly: true }), false);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
    assert.equal(paymentOutcome(restored), "terminal_busy");
    assert.equal(paymentActions(restored).canDelete, true);
    busy = false;
    assert.equal(await state.request(order, restored, { checkOnly: true }), false);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
    const resumed = state.request(order, restored);
    assert.equal(state.request(order, restored), resumed);
    assert.equal(await resumed, true);
    assert.equal(restored.transaction_id, "pay-60");
    assert.equal(restored.payment_ref_no, "rev-60");
    assert.equal(order.uuid, "order-1");
    assert.equal(restored.uuid, "line-1");
    assert.deepEqual(calls.filter(({ method }) => method === "revolut_start_payment")
        .map(({ args }) => args.slice(2, 4)), [["order-1", "line-1"], ["order-1", "line-1"]]);
});

test("repeated explicit busy starts stay removable and report each definitive rejection", async () => {
    const { state, order, line, errors, calls } = fixture({
        call(method) {
            return method === "revolut_start_payment" ? busyRejection : false;
        },
    });
    assert.equal(await state.request(order, line), false);
    assert.equal(await state.request(order, line), false);
    assert.equal(paymentActions(line).canDelete, true);
    assert.deepEqual(errors, ["terminal_busy", "terminal_busy"]);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 2);
});

test("a busy replacement preserves its safe predecessor through restoration and explicit resume", async () => {
    let starts = 0;
    const { state, order, line, calls } = fixture({
        call(method) {
            if (method === "revolut_start_payment") {
                starts += 1;
                if (starts === 1) {
                    return { operation_id: 61, state: "declined", retry_safe: true };
                }
                if (starts === 2) {
                    return { ...busyRejection, previous_operation_id: 61 };
                }
                return { operation_id: 62, state: "verified", payment_id: "pay-62", order_id: "rev-62" };
            }
            return false;
        },
    });
    assert.equal(await state.request(order, line), false);
    assert.equal(await state.request(order, line), false);
    line.set_payment_status("retry");
    restorePaymentLine(line);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(starts, 2);
    assert.equal(await state.request(order, line), true);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment")[2].args[6], 61);
    assert.equal(line.transaction_id, "pay-62");
});

for (const [reason, response] of [
    ["transport exception with busy text", new Error("An existing Revolut payment blocks this order or terminal.")],
    ["missing response", false],
    ["different order", { ...busyRejection, order_uuid: "other-order" }],
    ["different payment line", { ...busyRejection, payment_line_uuid: "other-line" }],
    ["different predecessor", { ...busyRejection, previous_operation_id: 61 }],
    ["missing dispatch proof", { ...busyRejection, dispatched: undefined }],
    ["possible dispatch", { ...busyRejection, dispatched: true }],
    ["surviving provider reference", { ...busyRejection, order_id: "rev-uncertain" }],
]) {
    test(`${reason} cannot establish a safe terminal-busy rejection`, async () => {
        const { state, order, line, calls, errors } = fixture({
            call(method) {
                if (method === "revolut_start_payment") {
                    if (response instanceof Error) {
                        throw response;
                    }
                    return response;
                }
                return false;
            },
        });
        assert.equal(await state.request(order, line), false);
        line.set_payment_status("retry");
        restorePaymentLine(line);
        assert.equal(await state.request(order, line, { checkOnly: true }), false);
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(paymentActions(line).retrySafe, false);
        assert.equal(orderActions(order).blocksCheckout, true);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        assert.deepEqual(errors, ["interrupted"]);
        assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
    });
}

test("a start rejection from lookup cannot clear an uncertain start", async () => {
    const { state, order, line, calls } = fixture({
        call(method) {
            return method === "revolut_find_payment" ? busyRejection : false;
        },
    });
    line.uiState.revolutStarted = true;
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(paymentOutcome(line), "interrupted");
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(calls.some(({ method }) => method === "revolut_start_payment"), false);
});

test("a discovered operation overrides earlier terminal-busy recovery", async () => {
    let finds = 0;
    const { state, order, line, calls } = fixture({
        call(method) {
            if (method === "revolut_start_payment") {
                return busyRejection;
            }
            if (method === "revolut_find_payment" && ++finds > 1) {
                return { operation_id: 63, state: "pending", provider_state: "processing" };
            }
            if (method === "revolut_poll_payment") {
                return { operation_id: 63, state: "unresolved", provider_state: "processing" };
            }
            return false;
        },
    });
    assert.equal(await state.request(order, line), false);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    line.set_payment_status("retry");
    restorePaymentLine(line);
    assert.equal(line.uiState.revolutOperationId, 63);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canEditAmount, false);
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

test("a late terminal-busy start response cannot clear a foreground timeout", async () => {
    const start = deferred();
    const { state, clock, order, line, calls } = fixture({
        call(method) {
            return method === "revolut_start_payment" ? start.promise : false;
        },
    });
    const request = state.request(order, line);
    await tick();
    clock.advance(60000);
    assert.equal(await request, false);
    start.resolve(busyRejection);
    await tick();
    assert.equal(paymentOutcome(line), "timed_out");
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

test("the payment busy contract cannot unlock a dispatched refund", async () => {
    const { state, order, line, calls } = fixture({
        refund: true,
        chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
        call(method) {
            if (method === "revolut_refund_sources") {
                return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
            }
            return method === "revolut_start_refund" ? busyRejection : false;
        },
    });
    assert.equal(await state.request(order, line), false);
    line.set_payment_status("retry");
    restorePaymentLine(line);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_refund").length, 1);
});

for (const refund of [false, true]) {
    test(`${refund ? "refund" : "payment"} discovery rejection can resume one first start on the same line`, async () => {
        let finds = 0;
        const { state, order, line, calls, errors } = fixture({
            refund,
            chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
            call(method) {
                if (method === `revolut_find_${refund ? "refund" : "payment"}` && ++finds === 1) {
                    throw new Error("read-only lookup unavailable");
                }
                if (method === "revolut_refund_sources") {
                    return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
                }
                if (method === `revolut_start_${refund ? "refund" : "payment"}`) {
                    return { operation_id: 50, state: "verified", payment_id: "paid-50", order_id: "rev-50" };
                }
                return false;
            },
        });
        assert.equal(await state.request(order, line), false);
        line.set_payment_status("retry");
        assert.deepEqual(order.payment_ids, [line]);
        assert.equal(paymentActions(line).canDelete, true);
        assert.equal(paymentActions(line).canEditAmount, true);
        assert.equal(orderActions(order).blocksAlternativeTender, false);
        assert.equal(paymentActions(line).retrySafe, true);
        assert.deepEqual(errors, ["discovery_interrupted"]);
        restorePaymentLine(line);
        assert.equal(await state.request(order, line), true);
        assert.equal(order.uuid, "order-1");
        assert.equal(line.uuid, "line-1");
        assert.equal(line.transaction_id, "paid-50");
        assert.equal(line.payment_ref_no, "rev-50");
        const starts = calls.filter(({ method }) => method.includes("revolut_start_"));
        assert.equal(starts.length, 1);
        assert.deepEqual(starts[0].args.slice(2, 4), ["order-1", "line-1"]);
    });

    test(`${refund ? "refund" : "payment"} discovery timeout unlocks preparation and ignores its late result`, async () => {
        const lookup = deferred();
        let finds = 0;
        const { state, clock, order, line, calls, errors } = fixture({
            refund,
            chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
            call(method) {
                if (method === `revolut_find_${refund ? "refund" : "payment"}`) {
                    return ++finds === 1 ? lookup.promise : false;
                }
                if (method === "revolut_refund_sources") {
                    return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
                }
                if (method === `revolut_start_${refund ? "refund" : "payment"}`) {
                    return { operation_id: 51, state: "verified", payment_id: "paid-51", order_id: "rev-51" };
                }
                return false;
            },
        });
        const first = state.request(order, line);
        assert.equal(state.request(order, line), first);
        await tick();
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(paymentActions(line).canEditAmount, false);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        assert.equal(orderActions(order).blocksCheckout, true);
        clock.advance(60000);
        assert.equal(await first, false);
        line.set_payment_status("retry");
        assert.deepEqual(errors, ["discovery_timed_out"]);
        assert.equal(paymentActions(line).canDelete, true);
        assert.equal(orderActions(order).blocksAlternativeTender, false);
        assert.equal(orderActions(order).blocksCheckout, false);
        assert.equal(paymentResponseSuccessful(line, true), false);
        assert.equal(calls.some(({ method }) => method.includes("revolut_start_")), false);
        restorePaymentLine(line);
        const resumed = state.request(order, line);
        assert.equal(state.request(order, line), resumed);
        assert.equal(await resumed, true);
        lookup.resolve({ operation_id: 99, state: "verified", payment_id: "stale", order_id: "stale" });
        await tick();
        assert.equal(line.transaction_id, "paid-51");
        assert.equal(line.payment_ref_no, "rev-51");
        assert.equal(calls.filter(({ method }) => method.includes("revolut_start_")).length, 1);
        assert.equal(line.uuid, "line-1");
    });

    test(`${refund ? "refund" : "payment"} cancellation racing initial discovery prevents a first start`, async () => {
        const lookup = deferred();
        const { state, order, line, calls } = fixture({
            refund,
            call(method) {
                if (method.includes("revolut_find_")) {
                    return lookup.promise;
                }
                if (method === "revolut_refund_sources") {
                    return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
                }
                if (method.includes("revolut_start_")) {
                    return { operation_id: 52, state: "verified", payment_id: "paid-52", order_id: "rev-52" };
                }
                return false;
            },
            chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
        });
        const request = state.request(order, line);
        await tick();
        const cancellation = state.cancel(order, line);
        lookup.resolve(false);
        assert.equal(await request, false);
        assert.equal(await cancellation, true);
        assert.equal(paymentActions(line).canDelete, true);
        assert.equal(line.transaction_id, false);
        assert.equal(calls.filter(({ method }) => method.includes("revolut_find_")).length, 1);
        assert.equal(calls.some(({ method }) => method.includes("revolut_start_") ||
            method === "revolut_cancel_payment"), false);
    });

    test(`${refund ? "refund" : "payment"} resumed discovery restores an existing operation before any start`, async () => {
        let finds = 0;
        const { state, order, line, calls } = fixture({
            refund,
            call(method) {
                if (method.includes("revolut_find_")) {
                    if (++finds === 1) {
                        throw new Error("lookup unavailable");
                    }
                    return { operation_id: 53, state: "pending", order_id: "rev-53" };
                }
                if (method.includes("revolut_poll_")) {
                    if (finds === 2) {
                        throw new Error("poll unavailable after discovery");
                    }
                    return { operation_id: 53, state: "verified", payment_id: "paid-53", order_id: "rev-53" };
                }
                return false;
            },
        });
        assert.equal(await state.request(order, line), false);
        line.set_payment_status("retry");
        restorePaymentLine(line);
        assert.equal(await state.request(order, line), false);
        assert.equal(line.uiState.revolutOperationId, 53);
        assert.equal(line.uiState.revolutSnapshot.order_id, "rev-53");
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        finds = 3;
        assert.equal(await state.request(order, line), true);
        assert.equal(line.payment_ref_no, "rev-53");
        assert.equal(calls.some(({ method }) => method.includes("revolut_start_")), false);
    });

    test(`${refund ? "refund" : "payment"} lost start response and empty discovery never unlock uncertain money`, async () => {
        const { state, order, line, calls } = fixture({
            refund,
            chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
            call(method) {
                if (method === "revolut_refund_sources") {
                    return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
                }
                if (method.includes("revolut_start_")) {
                    throw new Error("response lost after dispatch");
                }
                return false;
            },
        });
        assert.equal(await state.request(order, line), false);
        line.set_payment_status("retry");
        restorePaymentLine(line);
        assert.equal(await state.request(order, line), false);
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(paymentActions(line).canEditAmount, false);
        assert.equal(paymentActions(line).retrySafe, false);
        assert.equal(orderActions(order).blocksCheckout, true);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        assert.equal(calls.filter(({ method }) => method.includes("revolut_start_")).length, 1);
        assert.equal(line.uuid, "line-1");
    });

    if (refund) {
        test("authoritative refund absence proof unlocks only the same undispatched line", async () => {
            const { state, order, line, calls, errors } = fixture({
                refund: true,
                chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
                call(method) {
                    if (method === "revolut_refund_sources") {
                        return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
                    }
                    if (method === "revolut_start_refund") {
                        throw new Error("reservation rejected before dispatch");
                    }
                    if (method === "revolut_confirm_refund_absence") {
                        return {
                            dispatched: false, start_rejected: "no_refund_attempt",
                            order_uuid: order.uuid, payment_line_uuid: line.uuid,
                        };
                    }
                    return false;
                },
            });
            assert.equal(await state.request(order, line), false);
            assert.equal(paymentActions(line).canDelete, false);
            assert.equal(await state.request(order, line, { checkOnly: true }), false);
            assert.equal(paymentActions(line).canDelete, true);
            assert.equal(paymentActions(line).retrySafe, true);
            assert.equal(orderActions(order).blocksCheckout, false);
            assert.equal(line.uiState.revolutOriginalOperationId, false);
            assert.equal(line.uuid, "line-1");
            assert.equal(calls.filter(({ method }) => method === "revolut_start_refund").length, 1);
            assert.equal(calls.filter(({ method }) => method === "revolut_confirm_refund_absence").length, 1);
            assert.deepEqual(calls.find(({ method }) => method === "revolut_confirm_refund_absence").args,
                [[7], order.uuid, line.uuid, state.sessionId]);
            assert.equal(errors.at(-1), "no_refund_attempt");
        });

        test("refund absence proof for a different line never unlocks the uncertain line", async () => {
            const { state, order, line, calls } = fixture({
                refund: true,
                chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
                call(method) {
                    if (method === "revolut_refund_sources") {
                        return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
                    }
                    if (method === "revolut_start_refund") {
                        throw new Error("response lost after dispatch");
                    }
                    if (method === "revolut_confirm_refund_absence") {
                        return {
                            dispatched: false, start_rejected: "no_refund_attempt",
                            order_uuid: order.uuid, payment_line_uuid: "another-line",
                        };
                    }
                    return false;
                },
            });
            assert.equal(await state.request(order, line), false);
            assert.equal(await state.request(order, line, { checkOnly: true }), false);
            assert.equal(paymentActions(line).canDelete, false);
            assert.equal(orderActions(order).blocksCheckout, true);
            assert.equal(calls.filter(({ method }) => method === "revolut_start_refund").length, 1);
        });
    }

    test(`${refund ? "refund" : "payment"} restored legacy waiting state stays protected when discovery is empty`, async () => {
        const { state, order, line, calls } = fixture({
            refund,
            call(method) {
                return method.includes("revolut_start_")
                    ? { operation_id: 54, state: "verified", payment_id: "paid-54", order_id: "rev-54" }
                    : false;
            },
        });
        line.set_payment_status("waiting");
        restorePaymentLine(line);
        // Odoo changes the status before invoking the terminal interface.
        line.set_payment_status("waiting");
        assert.equal(await state.request(order, line), false);
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        assert.equal(calls.some(({ method }) => method.includes("revolut_start_")), false);
    });

    test(`${refund ? "refund" : "payment"} surviving transaction evidence overrides undispatched preparation`, async () => {
        const { state, order, line, calls } = fixture({ refund });
        line.uiState.revolutUndispatched = true;
        line.payment_ref_no = "surviving-reference";
        assert.equal(await state.request(order, line), false);
        assert.equal(line.payment_ref_no, "surviving-reference");
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(paymentActions(line).retrySafe, false);
        assert.equal(orderActions(order).blocksCheckout, true);
        assert.equal(calls.some(({ method }) => method.includes("revolut_start_")), false);
    });
}

test("verified cancellation result survives an older failed poll", async () => {
    const olderPoll = deferred();
    const { state, clock, order, line, calls } = fixture({
        call(method) {
            if (method === "revolut_start_payment") {
                return { operation_id: 1, state: "pending" };
            }
            if (method === "revolut_poll_payment") {
                return olderPoll.promise;
            }
            if (method === "revolut_cancel_payment") {
                return { operation_id: 1, state: "verified", payment_id: "pay-1", order_id: "rev-1" };
            }
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    clock.advance(1000);
    await tick();
    assert.equal(await state.cancel(order, line), false);
    olderPoll.resolve({ operation_id: 1, state: "failed", retry_safe: true });
    assert.equal(await request, true);
    assert.equal(paymentResponseSuccessful(line, false), true);
    assert.equal(line.payment_ref_no, "rev-1");
    assert.equal(paymentActions(line).blocksCheckout, false);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

test("verified poll survives a later cancellation transport failure", async () => {
    const poll = deferred();
    const cancellation = deferred();
    const { state, clock, order, line, errors } = fixture({
        call(method) {
            if (method === "revolut_start_payment") {
                return { operation_id: 5, state: "pending" };
            }
            if (method === "revolut_poll_payment") {
                return poll.promise;
            }
            if (method === "revolut_cancel_payment") {
                return cancellation.promise;
            }
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    clock.advance(1000);
    await tick();
    const cancel = state.cancel(order, line);
    poll.resolve({ operation_id: 5, state: "verified", payment_id: "pay-5", order_id: "rev-5" });
    await tick();
    cancellation.reject(new Error("connection lost after verification"));
    assert.equal(await cancel, false);
    assert.equal(await request, true);
    assert.equal(paymentOutcome(line), "verified");
    assert.equal(line.payment_ref_no, "rev-5");
    assert.deepEqual(errors, []);
});

test("foreground deadline keeps an uncertain start protected and reload reconciles it", async () => {
    const lostStart = deferred();
    let finds = 0;
    const { state, clock, order, line, calls } = fixture({
        call(method) {
            if (method === "revolut_find_payment") {
                return ++finds === 1 ? false : { operation_id: 2, state: "pending" };
            }
            if (method === "revolut_start_payment") {
                return lostStart.promise;
            }
            if (method === "revolut_poll_payment") {
                return { operation_id: 2, state: "verified", payment_id: "pay-2", order_id: "rev-2" };
            }
            return false;
        },
    });
    const first = state.request(order, line);
    await tick();
    clock.advance(60000);
    assert.equal(await first, false);
    assert.equal(line.uiState.revolutLocalOutcome, "timed_out");
    assert.equal(paymentActions(line).blocksCheckout, true);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    restorePaymentLine(line);
    assert.equal(await state.request(order, line), true);
    lostStart.resolve({ operation_id: 2, state: "failed", retry_safe: true });
    await tick();
    assert.equal(line.transaction_id, "pay-2");
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

test("repeated requests share one dispatch while separate split-tender lines stay independent", async () => {
    const pendingStart = deferred();
    const { state, order, line, calls } = fixture({
        call(method, args) {
            if (method === "revolut_start_payment") {
                return args[3] === "line-1" ? pendingStart.promise :
                    { operation_id: 4, state: "verified", payment_id: "pay-4", order_id: "rev-4" };
            }
            return false;
        },
    });
    const other = { ...line, uuid: "line-2", uiState: {}, payment_status: "pending" };
    order.payment_ids.push(other);
    const first = state.request(order, line);
    assert.equal(state.request(order, line), first);
    assert.equal(await state.request(order, other), true);
    assert.equal(paymentActions(other).blocksCheckout, false);
    assert.equal(orderActions(order).blocksCheckout, true);
    pendingStart.resolve({ operation_id: 3, state: "verified", payment_id: "pay-3", order_id: "rev-3" });
    assert.equal(await first, true);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 2);
});

test("refund dismissal never dispatches and dispatched refunds cannot be cancelled", async () => {
    const { state, order, line, calls } = fixture({
        refund: true,
        call(method) {
            if (method === "revolut_refund_sources") {
                return [{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }];
            }
            return false;
        },
    });
    assert.equal(await state.request(order, line), false);
    assert.equal(order.payment_ids.length, 0);
    assert.equal(calls.some(({ method }) => method === "revolut_start_refund"), false);
    order.payment_ids.push(line);
    line.uiState.revolutStarted = true;
    line.uiState.revolutOperationId = 11;
    line.uiState.revolutSnapshot = { operation_id: 11, state: "pending" };
    assert.equal(await state.cancel(order, line), false);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(calls.some(({ method }) => method === "revolut_cancel_payment"), false);
});

test("refund balance discovery stays guarded and dismissal cannot dispatch its late allocation", async () => {
    const sources = deferred();
    const { state, order, line, calls } = fixture({
        refund: true,
        call(method) {
            if (method === "revolut_refund_sources") {
                return sources.promise;
            }
            if (method === "revolut_start_refund") {
                return { operation_id: 55, state: "verified", payment_id: "paid-55", order_id: "rev-55" };
            }
            return false;
        },
        chooseAllocation: async () => ({ operationId: 10, amount: 12.34 }),
    });
    const request = state.request(order, line);
    await tick();
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    const cancellation = state.cancel(order, line);
    sources.resolve([{ operation_id: 10, payment_method_id: 7, remaining_minor: 1234 }]);
    assert.equal(await request, false);
    assert.equal(await cancellation, true);
    assert.equal(calls.some(({ method }) => method === "revolut_start_refund"), false);
    assert.equal(paymentActions(line).canDelete, true);
});

test("a safe payment replacement stays on the same logical line and retains its predecessor", async () => {
    let starts = 0;
    const { state, order, line, calls } = fixture({
        call(method) {
            if (method === "revolut_start_payment") {
                return ++starts === 1
                    ? { operation_id: 20, state: "declined", retry_safe: true }
                    : { operation_id: 21, state: "verified", payment_id: "pay-21", order_id: "rev-21" };
            }
            return false;
        },
    });
    assert.equal(await state.request(order, line), false);
    assert.equal(paymentActions(line).canEditAmount, true);
    assert.equal(await state.request(order, line), true);
    assert.equal(line.transaction_id, "pay-21");
    const startsSent = calls.filter(({ method }) => method === "revolut_start_payment");
    assert.equal(startsSent.length, 2);
    assert.equal(startsSent[1].args[6], 20);
});

test("reloaded refund reconciles its existing operation and preserves its reference", async () => {
    const { state, order, line, calls } = fixture({
        refund: true,
        projectVerified: async () => { order.revolut_payable_target = -10.05; },
        call(method) {
            if (method === "revolut_find_refund") {
                return { operation_id: 31, state: "pending" };
            }
            if (method === "revolut_poll_refund") {
                return { operation_id: 31, state: "verified", payment_id: "refund-31",
                    order_id: "rev-refund-31", return_total_minor: 1003 };
            }
            return false;
        },
    });
    line.uiState.revolutStarted = true;
    restorePaymentLine(line);
    assert.equal(line.payment_status, "retry");
    assert.equal(await state.request(order, line), true);
    assert.equal(line.payment_ref_no, "rev-refund-31");
    assert.equal(order.revolut_payable_target, -10.03);
    assert.equal(order.revolut_has_authority_exposure, true);
    assert.equal(paymentActions(line).blocksCheckout, false);
    assert.equal(calls.some(({ method }) => method === "revolut_start_refund"), false);
});

test("lost refund response and failed original read keep the same line for recovery", async () => {
    let originalReads = 0;
    const { state, order, line, calls, errors, preparationErrors } = fixture({
        refund: true,
        async restoreRefundOriginals() {
            if (++originalReads === 1) {
                throw new Error("original sale temporarily unavailable");
            }
        },
        call(method) {
            if (method === "revolut_find_refund") {
                return { operation_id: 32, state: "unresolved", original_order_id: "sale-32" };
            }
            if (method === "revolut_poll_refund") {
                return { operation_id: 32, state: "verified", payment_id: "refund-32",
                    order_id: "rev-refund-32", original_order_id: "sale-32" };
            }
            return false;
        },
    });
    line.uiState.revolutStarted = true;
    line.uiState.revolutOriginalOperationId = 12;
    restorePaymentLine(line);
    assert.equal(await state.request(order, line), false);
    assert.deepEqual(order.payment_ids, [line]);
    assert.equal(order.uuid, "order-1");
    assert.equal(line.uuid, "line-1");
    assert.equal(line.uiState.revolutOriginalOperationId, 12);
    assert.equal(paymentOutcome(line), "interrupted");
    assert.deepEqual(errors, ["interrupted"]);
    assert.deepEqual(preparationErrors, []);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.deepEqual(calls, []);

    assert.equal(await state.request(order, line), true);
    assert.equal(line.transaction_id, "refund-32");
    assert.equal(line.payment_ref_no, "rev-refund-32");
    assert.equal(line.uiState.revolutOperationId, 32);
    assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_refund", "revolut_poll_refund"]);
    assert.deepEqual(calls.map(({ args }) => args.slice(1, 4)), [
        ["order-1", "line-1"], [32, "order-1", "line-1"],
    ]);
});

test("surviving refund reference protects a line without a local start snapshot", async () => {
    let originalReads = 0;
    let finds = 0;
    const { state, order, line, calls, errors } = fixture({
        refund: true,
        async restoreRefundOriginals() {
            if (++originalReads === 1) {
                throw new Error("original sale unavailable");
            }
        },
        call(method) {
            if (method === "revolut_find_refund") {
                return ++finds === 1 ? false : { operation_id: 43, state: "pending" };
            }
            if (method === "revolut_poll_refund") {
                return { operation_id: 43, state: "verified", payment_id: "refund-43",
                    order_id: "rev-refund-43" };
            }
            return false;
        },
    });
    line.uiState.revolutOriginalOperationId = 12;
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(await state.request(order, line), false);
    assert.deepEqual(order.payment_ids, [line]);
    assert.equal(paymentOutcome(line), "interrupted");
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(await state.request(order, line), false);
    assert.deepEqual(errors, ["interrupted"]);
    assert.equal(calls.some(({ method }) => method === "revolut_start_refund"), false);
    assert.equal(await state.request(order, line), true);
    assert.equal(line.payment_ref_no, "rev-refund-43");
    assert.deepEqual(calls.map(({ method }) => method), [
        "revolut_find_refund", "revolut_confirm_refund_absence",
        "revolut_find_refund", "revolut_poll_refund",
    ]);
});

test("known refund reference survives an original-read timeout and is polled on retry", async () => {
    let originalReads = 0;
    const { state, order, line, calls, errors, preparationErrors } = fixture({
        refund: true,
        async restoreRefundOriginals() {
            if (++originalReads === 1) {
                throw new ForegroundTimeout();
            }
        },
        call(method) {
            if (method === "revolut_poll_refund") {
                return { operation_id: 44, state: "verified", payment_id: "refund-44",
                    order_id: "rev-refund-44", original_order_id: "sale-44" };
            }
            return false;
        },
    });
    line.uiState.revolutStarted = true;
    line.uiState.revolutOperationId = 44;
    line.uiState.revolutSnapshot = { operation_id: 44, state: "unresolved",
        order_id: "rev-refund-44", original_order_id: "sale-44" };
    assert.equal(await state.request(order, line), false);
    assert.deepEqual(order.payment_ids, [line]);
    assert.equal(line.uiState.revolutSnapshot.order_id, "rev-refund-44");
    assert.equal(line.uiState.revolutOperationId, 44);
    assert.equal(paymentOutcome(line), "timed_out");
    assert.deepEqual(errors, ["timed_out"]);
    assert.deepEqual(preparationErrors, []);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(await state.request(order, line), true);
    assert.equal(line.payment_ref_no, "rev-refund-44");
    assert.deepEqual(calls.map(({ method }) => method), [
        "revolut_mark_refund_timeout", "revolut_poll_refund",
    ]);
    assert.equal(calls.some(({ method }) => method === "revolut_start_refund"), false);
});

test("original-read failure before refund dispatch dismisses the allocation", async () => {
    const { state, order, line, calls, errors, preparationErrors } = fixture({
        refund: true,
        async restoreRefundOriginals() { throw new Error("original sale unavailable"); },
    });
    assert.equal(await state.request(order, line), false);
    assert.deepEqual(order.payment_ids, []);
    assert.deepEqual(preparationErrors, ["originals"]);
    assert.deepEqual(errors, []);
    assert.deepEqual(calls, []);
});

test("a failed refund can be removed for replacement but cannot be edited or settled", () => {
    const { order, line } = fixture({ refund: true });
    line.uiState.revolutStarted = true;
    line.uiState.revolutSnapshot = { operation_id: 41, state: "failed", retry_safe: true };
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).canEditAmount, false);
    assert.equal(orderActions(order).blocksAlternativeTender, false);
    assert.equal(orderActions(order).blocksCheckout, true);
});


test("cancelling payment preparation settles the native screen without dispatch or timeout", async () => {
    const prepared = deferred();
    const { state, clock, order, line, calls } = fixture({
        preparePayment: () => prepared.promise,
        call(method) {
            if (method === "revolut_start_payment") {
                return { operation_id: 80, state: "pending", order_id: "rev-80" };
            }
            return false;
        },
    });
    let busy = true;
    let requestResult;
    let cancelResult;
    const request = state.screenRequest(order, line, () => state.request(order, line))
        .then((result) => { requestResult = result; });
    await tick();
    const cancellation = state.screenCancel(order, line,
        () => { throw new Error("Cancellation must not resume an undispatched payment"); },
        () => { busy = false; }).then((result) => { cancelResult = result; });
    prepared.resolve({ status: "prepared", authorization_id: 1, cart_version: 1, tender_revision: 1 });
    await tick();
    assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_payment"]);
    assert.equal(requestResult, false);
    assert.equal(cancelResult, true);
    await Promise.all([request, cancellation]);
    assert.equal(clock.now(), 0);
    assert.equal(busy, false);
    assert.equal(line.get_payment_status(), "retry");
    assert.equal(line.uiState.revolutUndispatched, true);
    assert.equal(line.uiState.revolutDiscovering, false);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).canEditAmount, true);
    assert.equal(orderActions(order).blocksAlternativeTender, false);
    assert.equal(line.transaction_id, false);
});

test("cancelling explicit retry preparation preserves the prior final attempt without provider mutation", async () => {
    const prepared = deferred();
    const previous = { operation_id: 79, state: "declined", retry_safe: true,
        order_id: "rev-79", payment_id: "declined-79", provider_state: "declined" };
    const { state, clock, order, line, calls, errors } = fixture({
        preparePayment: () => prepared.promise,
        call(method) {
            if (method === "revolut_cancel_payment") {
                return { ...previous, state: "cancelled", provider_state: "cancelled" };
            }
            if (method === "revolut_start_payment") {
                return { operation_id: 82, state: "verified", order_id: "rev-82", payment_id: "paid-82" };
            }
            return false;
        },
    });
    line.uiState.revolutSnapshot = previous;
    line.uiState.revolutOperationId = previous.operation_id;
    line.set_payment_status("retry");
    const request = state.request(order, line);
    await tick();
    const cancellation = state.cancel(order, line);
    assert.equal(state.cancel(order, line), cancellation);
    prepared.resolve({ status: "prepared", authorization_id: 1, cart_version: 1, tender_revision: 1 });
    assert.equal(await request, false);
    assert.equal(await cancellation, true);
    assert.deepEqual(calls, []);
    assert.deepEqual(errors, []);
    assert.equal(clock.now(), 0);
    assert.equal(line.uiState.revolutSnapshot, previous);
    assert.equal(line.uiState.revolutOperationId, 79);
    assert.equal(line.uiState.revolutPreviousOperationId, undefined);
    assert.equal(paymentOutcome(line), "declined");
    assert.equal(paymentActions(line).retrySafe, true);
    assert.equal(paymentActions(line).canDelete, true);
    restorePaymentLine(line);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.deepEqual(calls, []);
    const resumed = state.request(order, line);
    assert.equal(state.request(order, line), resumed);
    assert.equal(await resumed, true);
    assert.deepEqual(calls.map(({ method }) => method), ["revolut_start_payment"]);
    assert.equal(calls[0].args[6], 79);
    assert.equal(previous.state, "declined");
    assert.equal(line.uiState.revolutSnapshot.operation_id, 82);
    assert.equal(line.transaction_id, "paid-82");
});

for (const priorAttempt of [false, true]) {
    for (const failure of ["rejected", "review_required", "timed_out"]) {
        test(`cancelled ${priorAttempt ? "retry" : "fresh"} preparation ${failure} never dispatches a late result`, async () => {
            const prepared = deferred();
            const previous = { operation_id: 78, state: "failed", retry_safe: true, order_id: "rev-78" };
            const { state, clock, order, line, calls } = fixture({
                preparePayment: () => prepared.promise,
            });
            if (priorAttempt) {
                line.uiState.revolutSnapshot = previous;
                line.uiState.revolutOperationId = 78;
                line.set_payment_status("retry");
            }
            const request = state.request(order, line);
            await tick();
            const cancellation = state.cancel(order, line);
            assert.equal(state.cancel(order, line), cancellation);
            if (failure === "rejected") {
                prepared.reject(new Error("Draft persistence failed"));
            } else if (failure === "review_required") {
                prepared.resolve({ status: "review_required", message: "Review the canonical cart" });
            } else {
                clock.advance(60000);
            }
            assert.equal(await request, false);
            assert.equal(await cancellation, true);
            assert.equal(line.uiState.revolutDiscovering, false);
            assert.equal(paymentActions(line).canDelete, true);
            assert.equal(paymentActions(line).retrySafe, true);
            if (priorAttempt) {
                assert.equal(line.uiState.revolutSnapshot, previous);
                assert.equal(line.uiState.revolutOperationId, 78);
            } else {
                assert.equal(line.uiState.revolutUndispatched, true);
                assert.equal(line.uiState.revolutStarted, false);
                assert.equal(line.transaction_id, false);
            }
            if (failure === "timed_out") {
                prepared.resolve({ status: "prepared", authorization_id: 1, cart_version: 1, tender_revision: 1 });
                await tick();
            }
            assert.deepEqual(calls.map(({ method }) => method), priorAttempt ? [] : ["revolut_find_payment"]);
        });
    }
}

test("a cancelled preparation stays undispatched through check and reload until one explicit resume", async () => {
    const prepared = deferred();
    const { state, clock, order, line, calls } = fixture({
        preparePayment: () => prepared.promise,
        call(method) {
            if (method === "revolut_start_payment") {
                return { operation_id: 81, state: "verified", order_id: "rev-81", payment_id: "paid-81" };
            }
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    const cancellation = state.cancel(order, line);
    assert.equal(state.cancel(order, line), cancellation);
    prepared.resolve({ status: "prepared", authorization_id: 1, cart_version: 1, tender_revision: 1 });
    assert.equal(await request, false);
    assert.equal(await cancellation, true);
    assert.equal(await state.cancel(order, line), true);
    line.set_payment_status("retry");
    assert.equal(paymentOutcome(line), "discovery_cancelled");
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    const reloaded = { ...line, uiState: { ...line.uiState } };
    order.payment_ids = [reloaded];
    restorePaymentLine(reloaded);
    assert.equal(await state.request(order, reloaded, { checkOnly: true }), false);
    assert.equal(calls.some(({ method }) => method !== "revolut_find_payment"), false);
    const resumed = state.screenRequest(order, reloaded, () => state.request(order, reloaded));
    const repeated = state.screenRequest(order, reloaded, () => state.request(order, reloaded));
    assert.deepEqual(await Promise.all([resumed, repeated]), [true, true]);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
    assert.equal(reloaded.transaction_id, "paid-81");
    assert.equal(reloaded.payment_ref_no, "rev-81");
    assert.equal(reloaded.uuid, "line-1");
    assert.equal(clock.now(), 0);
});

test("a rejected draft sale can be checked and removed without starting payment", async () => {
    const { state, order, line, calls, errors } = fixture({
        preparePayment: async () => {
            throw new Error("Select the exact original draft sale for Revolut payment.");
        },
        removeRecoveredPayment: async () => ({ ...unstartedProof, recovery_status: "retired" }),
    });
    order.id = 42;
    line.id = 43;
    assert.equal(await state.request(order, line), false);
    assert.equal(paymentActions(line).canEditAmount, true);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).canResume, true);
    assert.equal(orderActions(order).blocksAlternativeTender, false);
    assert.equal(paymentOutcome(line), "preparation_failed");
    assert.deepEqual(errors, ["preparation_failed"]);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(await state.removeRecoveredPayment(order, line), true);
    assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_payment", "revolut_find_payment"]);
});

for (const status of ["review_required", "approval_required", "stale"]) {
    test(`sale preparation offers Resume after a ${status} decision`, async () => {
        const { state, order, line, calls, errors } = fixture({
            preparePayment: async () => ({ status }),
        });
        assert.equal(await state.request(order, line), false);
        assert.equal(paymentActions(line).canResume, true);
        assert.equal(paymentOutcome(line), "authority_required");
        assert.deepEqual(errors, ["authority_required"]);
        assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_payment"]);
    });
}

test("verified checkout waits for the canonical gross and tip projection", async () => {
    const projection = deferred();
    const {state, order, line, calls} = fixture({
        projectVerified: async () => projection.promise,
        call(method) {
            if (method === "revolut_start_payment") {
                return {operation_id:1,state:"verified",payment_id:"captured",order_id:"provider-order"};
            }
            return false;
        },
    });
    let finished = false;
    const request = state.request(order,line).then((result) => {finished=true;return result;});
    await tick();
    assert.equal(finished,false);
    assert.equal(line.transaction_id,false);
    assert.equal(calls.filter(({method})=>method==="revolut_start_payment").length,1);
    projection.resolve();
    assert.equal(await request,true);
    assert.equal(line.transaction_id,"captured");
});

for (const refund of [false, true]) {
    test(`verified ${refund ? "refund" : "payment"} survives repeated checkout restoration failures and read-only recovery`, async () => {
        let connected = false;
        let restorations = 0;
        const result = { operation_id: 90, state: "verified", payment_id: "paid-90",
            order_id: "provider-90", authorization_id: refund ? false : 9,
            return_total_minor: refund ? 1234 : undefined };
        const { state, order, line, calls, errors } = fixture({
            refund,
            call(method) {
                if (method === (refund ? "revolut_find_refund" : "revolut_find_payment")) {
                    return result;
                }
                assert.fail(`Restoration must not dispatch or poll: ${method}`);
            },
            projectVerified: async () => {
                restorations++;
                if (!connected) {
                    throw new Error("canonical checkout connection lost");
                }
            },
        });
        for (let attempt = 0; attempt < 2; attempt++) {
            assert.equal(await state.request(order, line, { checkOnly: true }), false);
            line.handle_payment_response(false);
            assert.equal(line.get_payment_status(), "retry");
            assert.equal(paymentResponseSuccessful(line, true), false);
            assert.equal(line.uiState.revolutSnapshot, result);
            assert.equal(line.uiState.revolutOperationId, 90);
            assert.equal(paymentOutcome(line), "checkout_restore_failed");
            assert.equal(paymentActions(line).canDelete, false);
            assert.equal(paymentActions(line).shouldCancelBeforeDelete, false);
            assert.equal(paymentActions(line).retrySafe, false);
            assert.equal(orderActions(order).blocksCheckout, true);
            assert.equal(orderActions(order).blocksAlternativeTender, true);
        }
        assert.equal(restorations, 2);
        assert.deepEqual(errors, ["checkout_restore_failed", "checkout_restore_failed"]);
        connected = true;
        const recovered = state.request(order, line, { checkOnly: true });
        assert.equal(state.request(order, line, { checkOnly: true }), recovered);
        assert.equal(await recovered, true);
        line.handle_payment_response(true);
        assert.equal(line.get_payment_status(), "done");
        assert.equal(line.transaction_id, "paid-90");
        assert.equal(line.payment_ref_no, "provider-90");
        assert.equal(orderActions(order).blocksCheckout, false);
        assert.equal(calls.length, 1);
    });
}

for (const refund of [false, true]) {
    test(`verified ${refund ? "refund" : "payment"} bounds hung restoration and ignores its late completion after reload`, async () => {
        const late = deferred();
        let restorations = 0;
        const result = { operation_id: 91, state: "verified", payment_id: "paid-91",
            order_id: "provider-91", return_total_minor: refund ? 1003 : undefined };
        const { state, clock, order, line, calls } = fixture({
            refund,
            call: () => result,
            projectVerified: async () => {
                if (++restorations === 1) {
                    await late.promise;
                }
            },
        });
        const first = state.request(order, line, { checkOnly: true });
        await tick();
        assert.equal(line.uiState.revolutRestoringCheckout, true);
        assert.equal(paymentResponseSuccessful(line, true), false);
        assert.equal(orderActions(order).blocksCheckout, true);
        clock.advance(60000);
        assert.equal(await first, false);
        assert.equal(line.uiState.revolutRestoringCheckout, false);
        assert.equal(line.get_payment_status(), "retry");
        assert.equal(line.uiState.revolutSnapshot, result);
        // Native reload merges the server's done status before local recovery.
        line.set_payment_status("done");
        restorePaymentLine(line);
        assert.equal(line.get_payment_status(), "retry");
        const reloaded = { ...line, uiState: structuredClone(line.uiState) };
        order.payment_ids = [reloaded];
        assert.equal(await state.request(order, reloaded, { checkOnly: true }), true);
        reloaded.handle_payment_response(true);
        late.resolve();
        await tick();
        assert.equal(line.transaction_id, false);
        assert.equal(line.uiState.revolutCheckoutRestored, false);
        assert.equal(reloaded.get_payment_status(), "done");
        assert.equal(reloaded.transaction_id, "paid-91");
        assert.equal(reloaded.payment_ref_no, "provider-91");
        if (refund) {
            assert.equal(order.revolut_payable_target, -10.03);
        }
        assert.equal(orderActions(order).blocksCheckout, false);
        assert.equal(calls.length, 1);
    });
}

for (const refund of [false, true]) {
    for (const outcome of ["restored", "failed"]) {
        test(`native ${refund ? "refund" : "payment"} cancellation shares verified ${outcome} restoration without a second completion`, async () => {
            const projection = deferred();
            let restorations = 0;
            const { state, order, line, calls } = fixture({
                refund,
                call: () => ({ operation_id: 92, state: "verified", payment_id: "paid-92", order_id: "provider-92" }),
                projectVerified: async () => { restorations++; await projection.promise; },
            });
            let busy = false;
            let completions = 0;
            const invoke = async () => {
                busy = true;
                try {
                    const successful = await state.request(order, line);
                    line.handle_payment_response(successful);
                    if (successful) {
                        completions++;
                    }
                    return successful;
                } finally {
                    busy = false;
                }
            };
            const request = state.screenRequest(order, line, invoke);
            await tick();
            const cancellation = state.screenCancel(order, line,
                () => state.screenRequest(order, line, invoke), () => { busy = false; });
            await tick();
            assert.equal(restorations, 1);
            assert.equal(orderActions(order).blocksCheckout, true);
            assert.equal(busy, true);
            if (outcome === "restored") {
                projection.resolve();
            } else {
                projection.reject(new Error("checkout connection lost"));
            }
            assert.equal(await request, outcome === "restored");
            assert.equal(await cancellation, false);
            assert.equal(completions, outcome === "restored" ? 1 : 0);
            assert.equal(line.get_payment_status(), outcome === "restored" ? "done" : "retry");
            assert.equal(busy, false);
            assert.equal(line.uiState.revolutSnapshot.state, "verified");
            assert.equal(calls.length, 1);
            if (outcome === "restored") {
                await state.screenCancel(order, line,
                    () => state.screenRequest(order, line, invoke), () => { busy = false; });
                assert.equal(completions, 1, "a queued cancellation after completion must not finish twice");
            }
        });
    }
}

test("a deferred unresolved status stays guarded until a fresh late capture", async () => {
    let polls = 0;
    const { state, clock, order, line, calls, errors } = fixture({
        call(method) {
            if (method === "revolut_find_payment") {
                return { operation_id: 74, state: "unresolved", retry_safe: false };
            }
            if (method === "revolut_poll_payment") {
                polls++;
                return polls === 1
                    ? { operation_id: 74, state: "unresolved", observation_deferred: true, retry_safe: false }
                    : { operation_id: 74, state: "verified", payment_id: "pay-74", order_id: "rev-74" };
            }
            return false;
        },
    });
    line.uiState.revolutStarted = true;
    let finished = false;
    const request = state.request(order, line, { checkOnly: true }).then((result) => {
        finished = true;
        return result;
    });
    await tick();
    clock.advance(999);
    await tick();
    assert.equal(finished, false);
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(line.transaction_id, false);
    assert.deepEqual(errors, []);
    clock.advance(1);
    assert.equal(await request, true);
    assert.equal(line.transaction_id, "pay-74");
    assert.equal(polls, 2);
    assert.equal(calls.some(({ method }) => method === "revolut_start_payment"), false);
});

test("one Cancel waits through a deferred observation without the unresolved warning", async () => {
    let cancellations = 0;
    const { state, clock, order, line, calls, errors } = fixture({
        call(method) {
            assert.equal(method, "revolut_cancel_payment");
            cancellations++;
            return cancellations === 1
                ? { operation_id: 46, state: "pending", provider_state: "pending", retry_safe: false,
                    observation_deferred: true, observation_in_progress: true, next_check_seconds: 1 }
                : { operation_id: 46, state: "cancelled", provider_state: "cancelled", retry_safe: true };
        },
    });
    state.remember(line, { operation_id: 46, state: "pending", provider_state: "pending", retry_safe: false });
    const cancellation = state.screenCancel(order, line, async () => {}, () => {});
    await tick();
    assert.deepEqual(errors, [], "an observation owned by polling must not become an unresolved-payment warning");
    assert.equal(line.get_payment_status(), "waitingCancel");
    assert.equal(paymentActions(line).canDelete, false);
    clock.advance(1000);
    assert.equal(await cancellation, true, "one click must complete cancellation after the observation is available");
    assert.equal(cancellations, 2);
    assert.deepEqual(errors, ["cancelled"]);
    assert.equal(line.get_payment_status(), "retry");
    assert.equal(calls.some(({ method }) => method === "revolut_start_payment"), false);
});

for (const finalState of ["cancelled", "verified"]) {
    test(`Cancel shares an active poll's late ${finalState} result without another cancellation RPC`, async () => {
        const poll = deferred();
        const { state, clock, order, line, calls, errors } = fixture({
            call(method) {
                if (method === "revolut_start_payment") {
                    return { operation_id: 46, state: "pending" };
                }
                if (method === "revolut_poll_payment") {
                    return poll.promise;
                }
                if (method === "revolut_cancel_payment") {
                    return { operation_id: 46, state: "unresolved", observation_deferred: true,
                        observation_in_progress: true, retry_safe: false };
                }
                return false;
            },
        });
        const screen = state.screenRequest(order, line, async () => {
            const successful = await state.request(order, line);
            line.handle_payment_response(successful);
            return successful;
        });
        await tick();
        clock.advance(1000);
        await tick();
        let completions = 0;
        let idle = 0;
        const cancellation = state.screenCancel(order, line,
            async () => { completions++; }, () => { idle++; });
        const shared = state.cancel(order, line);
        assert.equal(state.cancel(order, line), shared);
        await tick();
        assert.equal(line.get_payment_status(), "waitingCancel");
        assert.deepEqual(errors, []);
        assert.equal(paymentActions(line).canDelete, false);
        poll.resolve({ operation_id: 46, state: finalState, retry_safe: finalState === "cancelled",
            payment_id: finalState === "verified" ? "pay-46" : false, order_id: "rev-46" });
        await tick();
        clock.advance(1000);
        assert.equal(await cancellation, finalState === "cancelled");
        assert.equal(await screen, finalState === "verified");
        assert.equal(line.get_payment_status(), finalState === "verified" ? "done" : "retry");
        assert.deepEqual(errors, finalState === "verified" ? [] : ["cancelled"]);
        assert.equal(completions, 0, "the active screen request owns completion");
        assert.equal(idle, finalState === "cancelled" ? 1 : 0);
        assert.equal(calls.filter(({ method }) => method === "revolut_cancel_payment").length, 1);
        assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
    });
}

for (const outcome of ["cancelled", "verified", "unresolved", "processing", "offline", "timeout"]) {
    test(`deferred Cancel handles ${outcome} without releasing uncertain payment guards`, async () => {
        let cancellations = 0;
        const { state, clock, order, line, calls, errors } = fixture({
            call(method) {
                assert.equal(method, "revolut_cancel_payment");
                cancellations++;
                if (cancellations === 1 || outcome === "timeout") {
                    return { operation_id: 46, state: "unresolved", observation_deferred: true,
                        retry_safe: false };
                }
                if (outcome === "offline") {
                    throw new Error("connection lost");
                }
                return { operation_id: 46, state: outcome === "processing" ? "pending" : outcome,
                    provider_state: outcome, retry_safe: outcome === "cancelled",
                    observation_deferred: false, payment_id: "pay-46", order_id: "rev-46" };
            },
        });
        state.remember(line, { operation_id: 46, state: "pending", retry_safe: false });
        let completions = 0;
        const cancellation = state.screenCancel(order, line,
            async () => { completions++; }, () => {});
        await tick();
        assert.deepEqual(errors, []);
        assert.equal(line.get_payment_status(), "waitingCancel");
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        clock.advance(outcome === "timeout" ? 60000 : 1000);
        assert.equal(await cancellation, outcome === "cancelled");
        assert.equal(completions, outcome === "verified" ? 1 : 0);
        assert.equal(paymentActions(line).canDelete, outcome === "cancelled");
        assert.equal(orderActions(order).blocksCheckout, !["verified", "cancelled"].includes(outcome));
        assert.deepEqual(errors, outcome === "verified" ? [] : [
            outcome === "timeout" ? "timed_out" : outcome === "offline" ? "interrupted" : outcome,
        ]);
        assert.equal(cancellations, outcome === "timeout" ? 1 : 2);
        assert.ok(calls.every(({ args }) => JSON.stringify(args) ===
            JSON.stringify([[7], 46, "order-1", "line-1"])), "only reconcile the original attempt");
    });
}

for (const refund of [false, true]) {
    test(`native draft sync preserves ${refund ? "pending refund" : "cancelled payment"} recovery actions`, async () => {
        const { state, order, line, calls } = fixture({ refund });
        line.uiState.revolutStarted = true;
        line.uiState.revolutSnapshot = { operation_id: 51,
            state: refund ? "pending" : "cancelled", retry_safe: !refund };
        line.uiState.revolutOperationId = 51;
        // sync_from_ui can return the waiting status serialized before recovery.
        line.payment_status = "waiting";
        state.afterSync(order, line);
        assert.equal(line.get_payment_status(), "retry");
        assert.equal(paymentOutcome(line), refund ? "pending" : "cancelled");
        assert.equal(line.uiState.revolutOperationId, 51);
        assert.deepEqual(calls, []);
    });
}

test("native sync during polling does not abandon the request and its completion restores recovery", async () => {
    const response = deferred();
    const { state, order, line, calls } = fixture({ call(method) {
        if (method === "revolut_start_payment") return { operation_id: 52, state: "pending" };
        if (method === "revolut_poll_payment") return response.promise;
    } });
    const request = state.request(order, line);
    await tick();
    line.payment_status = "waiting";
    state.afterSync(order, line);
    assert.equal(line.uiState.revolutStarted, true);
    state.clock.advance(1000);
    await tick();
    response.resolve({ operation_id: 52, state: "cancelled", retry_safe: true });
    assert.equal(await request, false);
    assert.equal(line.get_payment_status(), "retry");
    assert.equal(paymentOutcome(line), "cancelled");
    assert.equal(calls.filter(({method}) => method === "revolut_start_payment").length, 1);
});

test("revoked register discovery explains access without saving or dispatching a payment", async () => {
    let prepared = false;
    const { state, order, line, calls, errors } = fixture({
        preparePayment: async () => { prepared = true; },
        call(method) {
            if (method === "revolut_find_payment") {
                throw { data: { name: "odoo.exceptions.AccessError", message: "Ask an administrator to grant your backend user Revolut access to this register." } };
            }
        },
    });
    assert.equal(await state.request(order, line), false);
    assert.equal(prepared, false);
    assert.equal(paymentOutcome(line), "register_access_denied");
    assert.deepEqual(errors, ["register_access_denied"]);
    assert.deepEqual(calls[0].args, [[7], "order-1", "line-1", 8]);
    assert.equal(calls.length, 1);
});

test("access revoked during preparation remains an access explanation", async () => {
    const { state, order, line, errors } = fixture({ preparePayment: async () => {
        throw { data: { name: "odoo.exceptions.AccessError", message: "Register access revoked" } };
    } });
    assert.equal(await state.request(order, line), false);
    assert.equal(paymentOutcome(line), "register_access_denied");
    assert.deepEqual(errors, ["register_access_denied"]);
    assert.equal(line.uiState.revolutUndispatched, true);
});

test("native draft sync preserves restored verified completion", () => {
    const { state, order, line } = fixture();
    line.uiState.revolutSnapshot = { operation_id: 61, state: "verified" };
    line.uiState.revolutCheckoutRestored = true;
    line.payment_status = "waiting";
    state.afterSync(order, line);
    assert.equal(line.get_payment_status(), "done");
    assert.equal(paymentResponseSuccessful(line, true), true);
});


const unstartedProof = {
    recovery_status: "unstarted", dispatched: false, recovery_revision: 2,
    order_id: 42, order_uuid: "order-1", payment_id: 43, payment_line_uuid: "line-1",
};

function savedUnstarted(options = {}) {
    const context = fixture(options);
    context.order.id = 42;
    context.line.id = 43;
    context.line.payment_status = "waiting";
    restorePaymentLine(context.line);
    return context;
}

test("explicit status recovery unlocks the original saved unstarted tender without charging", async () => {
    let recoveries = 0;
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => { recoveries++; return unstartedProof; },
    });
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(recoveries, 1);
    assert.equal(paymentActions(line).canResume, true);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(orderActions(order).blocksAlternativeTender, false);
    assert.equal(line.uuid, "line-1");
    assert.equal(line.id, 43);
    assert.equal(calls.some(({ method }) => method.includes("start")), false);
});

test("a locally zeroed saved tender can be removed but never resumed", async () => {
    const { state, order, line } = savedUnstarted({ recoverPayment: async () => unstartedProof });
    line.amount = 0;
    await state.request(order, line, { checkOnly: true });
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(paymentActions(line).canResume, false);
});

test("checking a saved zero tender allows removal without offering another charge", async () => {
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => ({ ...unstartedProof, removal_only: true }),
        removeRecoveredPayment: async () => ({
            ...unstartedProof, recovery_status: "retired", recovery_revision: 3,
        }),
    });
    line.amount = 2; // The browser amount is stale.
    await state.request(order, line, { checkOnly: true });
    assert.equal(paymentActions(line).canResume, false);
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(paymentActions(line).canEditAmount, false);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(await state.request(order, line), false);
    assert.equal(await state.removeRecoveredPayment(order, line), true);
    assert.equal(calls.some(({ method }) => method.includes("start") || method.includes("cancel")), false);
});

test("saved tender deletion rechecks server authority and repeated denied recovery stays visible", async () => {
    let recoveries = 0;
    const { state, order, line, calls, errors } = savedUnstarted({
        recoverPayment: async () => {
            recoveries++;
            if (recoveries === 1) return unstartedProof;
            throw new Error("Recovery unavailable");
        },
    });
    let idle = 0;
    const cancel = () => state.screenCancel(order, line, async () => {
        throw new Error("Removal must not resume payment");
    }, () => { idle++; });
    assert.equal(await cancel(), true);
    assert.equal(paymentActions(line).canResume, true);
    assert.equal(await cancel(), false);
    assert.equal(await cancel(), false);
    assert.equal(recoveries, 3);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(idle, 3);
    assert.deepEqual(errors, ["interrupted", "interrupted"]);
    assert.equal(calls.some(({ method }) => method.includes("start") || method.includes("cancel")), false);
});

test("recovery coalesces duplicate status clicks and only explicit Resume sends a fresh authorized start", async () => {
    const proof = deferred();
    let recoveries = 0;
    let preparations = 0;
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => { recoveries++; return proof.promise; },
        preparePayment: async () => {
            preparations++;
            return { status: "prepared", authorization_id: 31, cart_version: 4, tender_revision: 2 };
        },
        call(method) {
            return method === "revolut_start_payment"
                ? { operation_id: 71, state: "verified", payment_id: "paid-71", order_id: "sale-71" }
                : false;
        },
    });
    const first = state.request(order, line, { checkOnly: true });
    assert.equal(state.request(order, line, { checkOnly: true }), first);
    await tick();
    assert.equal(paymentActions(line).canResume, false);
    assert.equal(paymentActions(line).canDelete, false);
    proof.resolve(unstartedProof);
    assert.equal(await first, false);
    assert.equal(recoveries, 1);
    assert.equal(preparations, 0);
    const resume = state.request(order, line);
    assert.equal(state.request(order, line), resume);
    assert.equal(await resume, true);
    assert.equal(preparations, 1);
    const starts = calls.filter(({ method }) => method === "revolut_start_payment");
    assert.equal(starts.length, 1);
    assert.deepEqual(starts[0].args.slice(-3), [31, 4, 2]);
    assert.equal(line.id, 43);
    assert.equal(line.transaction_id, "paid-71");
});

test("timed out recovery ignores late proof, keeps native removal guarded and supports visible retry", async () => {
    const late = deferred();
    let recoveries = 0;
    const { state, clock, order, line, errors } = savedUnstarted({
        recoverPayment: async () => ++recoveries === 1 ? late.promise : unstartedProof,
    });
    let idle = 0;
    const cancel = state.screenCancel(order, line, async () => {}, () => { idle++; });
    await tick();
    clock.advance(60000);
    assert.equal(await cancel, false);
    assert.equal(idle, 1);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canResume, false);
    late.resolve(unstartedProof);
    await tick();
    assert.equal(paymentActions(line).canDelete, false);
    assert.deepEqual(errors, ["timed_out"]);
    assert.equal(await state.screenCancel(order, line, async () => {}, () => { idle++; }), true);
    assert.equal(idle, 2);
    assert.equal(paymentActions(line).canResume, true);
});

for (const invalidProof of [
    { ...unstartedProof, payment_id: 44 },
    { ...unstartedProof, order_id: 99 },
    { ...unstartedProof, payment_line_uuid: "another-line" },
    { ...unstartedProof, dispatched: true },
    { ...unstartedProof, recovery_revision: 0 },
    false,
]) {
    test(`incomplete or mismatched recovery proof remains guarded: ${JSON.stringify(invalidProof)}`, async () => {
        const { state, order, line, calls } = savedUnstarted({ recoverPayment: async () => invalidProof });
        assert.equal(await state.request(order, line, { checkOnly: true }), false);
        assert.equal(paymentActions(line).canResume, false);
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(calls.some(({ method }) => method.includes("start")), false);
    });
}

test("recovery that finds a concurrent existing operation retains its exposure", async () => {
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => ({ operation_id: 72, state: "unresolved", retry_safe: false }),
        call(method) {
            return method === "revolut_poll_payment" ? { operation_id: 72, state: "unresolved", retry_safe: false } : false;
        },
    });
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(paymentActions(line).canResume, false);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(calls.some(({ method }) => method.includes("start")), false);
});


for (const pollResult of ["sleeping", "offline", "verified"]) {
    test(`confirmed Cancel settles a ${pollResult} poll before removal`, async () => {
        const inFlight = pollResult !== "sleeping";
        const poll = deferred();
        let removals = 0;
        const { state, order, line, clock, calls, errors } = fixture({
            call(method) {
                if (method === "revolut_start_payment") {
                    return { operation_id: 46, state: "pending" };
                }
                if (method === "revolut_poll_payment") {
                    return poll.promise;
                }
                if (method === "revolut_cancel_payment") {
                    return { operation_id: 46, state: "cancelled", retry_safe: true };
                }
                return false;
            },
            removeRecoveredPayment: async () => {
                removals++;
                return { ...unstartedProof, recovery_status: "retired" };
            },
        });
        order.id = 42;
        line.id = 43;
        const request = state.request(order, line);
        await tick();
        if (inFlight) {
            clock.advance(1000);
            await tick();
        }
        assert.equal(await state.screenCancel(order, line, () => {}, () => {}), true);
        const removal = state.removeRecoveredPayment(order, line);
        await tick();
        if (inFlight) {
            assert.equal(removals, 0);
            if (pollResult === "verified") {
                poll.resolve({ operation_id: 46, state: "verified", payment_id: "paid-46", order_id: "rev-46" });
                assert.equal(await request, true);
                assert.equal(await removal, false);
                assert.equal(removals, 0);
                assert.equal(line.transaction_id, "paid-46");
                assert.equal(paymentActions(line).canDelete, false);
                return;
            }
            poll.reject(new Error("Late poll lost its connection"));
        } else {
            clock.advance(1000);
            await tick();
            poll.resolve({ operation_id: 46, state: "pending" });
        }
        assert.equal(await request, false);
        assert.equal(await removal, true);
        assert.equal(removals, 1);
        assert.equal(calls.filter(({method}) => method === "revolut_poll_payment").length, Number(inFlight));
        assert.deepEqual(errors, ["cancelled"]);
    });
}

test("lost zero-line removal can still check for a committed retirement", async () => {
    let retired = false;
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => retired
            ? { ...unstartedProof, recovery_status: "retired" }
            : { ...unstartedProof, removal_only: true },
        removeRecoveredPayment: async () => {
            retired = true;
            throw new Error("Lost response");
        },
    });
    line.amount = 0;
    await state.request(order, line, { checkOnly: true });
    assert.equal(paymentActions(line).removalOnly, true);
    assert.equal(await state.removeRecoveredPayment(order, line), false);
    assert.equal(paymentActions(line).removalOnly, false);
    assert.equal(paymentActions(line).retrySafe, false);
    await state.request(order, line, { checkOnly: true });
    assert.equal(line.uiState.revolutRecoveredRetired, true);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(calls.some(({ method }) => method.includes("start")), false);
});

test("losing the removal response after cancellation keeps only safe removal available", async () => {
    let attempts = 0;
    const { state, order, line, calls, errors } = savedUnstarted({
        removeRecoveredPayment: async () => {
            if (++attempts === 1) {
                throw new Error("Lost response");
            }
            return { ...unstartedProof, recovery_status: "retired" };
        },
    });
    state.remember(line, { operation_id: 46, state: "cancelled", retry_safe: true });
    assert.equal(await state.removeRecoveredPayment(order, line), false);
    assert.equal(paymentActions(line).removalOnly, true);
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(await state.request(order, line), false);
    assert.equal(await state.removeRecoveredPayment(order, line), true);
    assert.deepEqual(errors, []);
    assert.deepEqual(calls, []);
});

test("a refused removal explains the problem on the cancelled line without enabling a charge", async () => {
    let refusal;
    const { state, order, line, errors, calls } = savedUnstarted({
        removeRecoveredPayment: async () => {
            if (refusal) {
                throw { data: { name: refusal } };
            }
            return { ...unstartedProof, recovery_status: "retired" };
        },
    });
    state.remember(line, { operation_id: 46, state: "cancelled", retry_safe: true });
    for (const [name, outcome] of [
        ["odoo.exceptions.AccessError", "register_access_denied"],
        ["odoo.exceptions.UserError", "removal_blocked"],
    ]) {
        refusal = name;
        assert.equal(await state.removeRecoveredPayment(order, line), false);
        assert.equal(paymentOutcome(line), outcome);
        assert.equal(paymentActions(line).removalOnly, true);
        assert.equal(paymentActions(line).canDelete, true);
        assert.equal(orderActions(order).blocksCheckout, true);
    }
    assert.deepEqual(errors, []);
    assert.equal(await state.request(order, line), false);
    refusal = false;
    assert.equal(await state.removeRecoveredPayment(order, line), true);
    assert.deepEqual(calls, []);
});

test("native removal consumes durable retired authority before releasing the local tender", async () => {
    const retirement = deferred();
    let removals = 0;
    const { state, order, line } = savedUnstarted({
        recoverPayment: async () => unstartedProof,
        removeRecoveredPayment: async () => { removals++; return retirement.promise; },
    });
    await state.request(order, line, { checkOnly: true });
    const remove = state.removeRecoveredPayment(order, line);
    assert.equal(state.removeRecoveredPayment(order, line), remove);
    await tick();
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canResume, false);
    retirement.resolve({ ...unstartedProof, recovery_status: "retired", recovery_revision: 3 });
    assert.equal(await remove, true);
    assert.equal(removals, 1);
    assert.equal(paymentActions(line).canDelete, true);
});

test("concurrent removal retains a winning operation and never releases the local tender", async () => {
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => unstartedProof,
        removeRecoveredPayment: async () => ({ operation_id: 74, state: "unresolved", retry_safe: false }),
    });
    await state.request(order, line, { checkOnly: true });
    assert.equal(await state.removeRecoveredPayment(order, line), false);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canResume, false);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    assert.equal(calls.some(({ method }) => method.includes("start")), false);
});

test("offline retirement remains guarded and late timeout authority cannot remove or restart the tender", async () => {
    const late = deferred();
    const { state, clock, order, line, errors, calls } = savedUnstarted({
        recoverPayment: async () => unstartedProof,
        removeRecoveredPayment: () => late.promise,
    });
    await state.request(order, line, { checkOnly: true });
    const removal = state.removeRecoveredPayment(order, line);
    const cancel = state.cancel(order, line);
    assert.equal(cancel, removal);
    const attemptedResume = state.request(order, line);
    await tick();
    state.afterSync(order, line);
    assert.equal(paymentActions(line).canDelete, false);
    clock.advance(60000);
    assert.equal(await removal, false);
    assert.equal(await attemptedResume, false);
    late.resolve({ ...unstartedProof, recovery_status: "retired", recovery_revision: 3 });
    await tick();
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canResume, false);
    assert.deepEqual(errors, ["timed_out"]);
    assert.equal(calls.some(({ method }) => method.includes("start")), false);
});

test("native sync and reload require current recovery authority before re-exposing safe actions", async () => {
    let recoveries = 0;
    const { state, order, line } = savedUnstarted({
        recoverPayment: async () => { recoveries++; return unstartedProof; },
    });
    await state.request(order, line, { checkOnly: true });
    assert.equal(paymentActions(line).canResume, true);
    state.afterSync(order, line);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canResume, false);
    await state.request(order, line, { checkOnly: true });
    assert.equal(paymentActions(line).canResume, true);
    restorePaymentLine(line);
    assert.equal(paymentActions(line).canDelete, false);
    await state.request(order, line, { checkOnly: true });
    assert.equal(paymentActions(line).canResume, true);
    assert.equal(recoveries, 3);
});

test("native deletion that classifies a winning start retains exposure without a provider cancellation", async () => {
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => ({ operation_id: 75, state: "pending", retry_safe: false }),
        call(method) {
            if (method === "revolut_find_payment") return false;
            throw new Error("Recovery must not send a provider operation");
        },
    });
    let idle = 0;
    assert.equal(await state.screenCancel(order, line, async () => {}, () => { idle++; }), false);
    assert.equal(idle, 1);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(paymentActions(line).canResume, false);
    assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_payment"]);
});

test("a lost retirement response recovers the tombstone for removal while prohibiting Resume", async () => {
    const retired = { ...unstartedProof, recovery_status: "retired", recovery_revision: 3 };
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => retired,
        removeRecoveredPayment: async () => retired,
    });
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(paymentActions(line).canResume, false);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(await state.screenCancel(order, line, async () => {}, () => {}), true);
    assert.equal(await state.removeRecoveredPayment(order, line), true);
    assert.equal(calls.some(({ method }) => method.includes("start")), false);
});

test("a retired tender offers status and removal and cannot initiate a new preparation", async () => {
    let preparations = 0;
    const { state, order, line, calls } = savedUnstarted({
        recoverPayment: async () => ({ ...unstartedProof, recovery_status: "retired", recovery_revision: 3 }),
        preparePayment: async () => { preparations++; throw new Error("Retired tender cannot prepare"); },
    });
    await state.request(order, line, { checkOnly: true });
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(await state.request(order, line), false);
    assert.equal(preparations, 0);
    assert.equal(calls.some(({ method }) => method.includes("start")), false);
});

test("preparation fenced by concurrent recovery requires Check status before same-tender Resume", async () => {
    let preparations = 0;
    const { state, order, line, calls } = fixture({
        preparePayment: async () => {
            if (++preparations === 1) {
                const error = new Error("Recovery changed this tender. Check status before resuming.");
                error.revolutRecoveryRequired = true;
                throw error;
            }
            return { status: "prepared", authorization_id: 32, cart_version: 1, tender_revision: 1 };
        },
        recoverPayment: async () => unstartedProof,
        call(method) {
            return method === "revolut_start_payment"
                ? { operation_id: 76, state: "verified", payment_id: "paid-76", order_id: "sale-76" }
                : false;
        },
    });
    order.id = 42;
    line.id = 43;
    assert.equal(await state.request(order, line), false);
    assert.equal(paymentActions(line).canResume, false);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(calls.some(({ method }) => method === "revolut_start_payment"), false);
    assert.equal(await state.request(order, line, { checkOnly: true }), false);
    assert.equal(paymentActions(line).canResume, true);
    assert.equal(await state.request(order, line), true);
    assert.equal(preparations, 2);
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});


for (const kind of ["payment", "refund"]) {
    test(`native saved ${kind} sync requires restoration after losing verified references`, async () => {
        const { state, order, line, calls } = fixture({ refund: kind === "refund" });
        state.remember(line, { operation_id: 81, kind, state: "verified",
            payment_id: "transaction-81", order_id: "order-81", return_total_minor: 1234 });
        await state.setVerified(line);
        line.handle_payment_response(true);
        // A native saved-draft refresh carries the pre-verification references.
        line.transaction_id = false;
        line.payment_ref_no = false;
        line.payment_status = "waiting";
        state.afterSync(order, line);
        assert.equal(line.get_payment_status(), "retry");
        assert.equal(paymentResponseSuccessful(line, true), false);
        assert.equal(paymentActions(line).blocksCheckout, true);
        assert.equal(await state.request(order, line, { checkOnly: true }), true);
        assert.equal(line.transaction_id, "transaction-81");
        assert.equal(line.payment_ref_no, "order-81");
        assert.deepEqual(calls, []);
    });
}

test("deployment restriction preserves payment and refund exposure with specific feedback", async () => {
    for (const refund of [false, true]) {
        const blocked = { data: {
            name: "odoo.addons.pos_revolut.models.pos_payment_method.RevolutEnvironmentError",
            message: "Production Revolut access is disabled in this Odoo.sh test environment.",
        } };
        const { state, order, line, errors, calls } = fixture({ refund, call() { throw blocked; } });
        line.uiState.revolutOperationId = 52;
        line.uiState.revolutStarted = true;
        line.uiState.revolutSnapshot = {
            operation_id: 52, state: "unresolved", order_id: "original-order",
            payment_intent_id: "original-intent", retry_safe: false,
        };
        const before = structuredClone(line.uiState.revolutSnapshot);
        assert.equal(await state.request(order, line), false);
        assert.equal(paymentOutcome(line), "environment_blocked");
        assert.deepEqual(errors, ["environment_blocked"]);
        assert.deepEqual(line.uiState.revolutSnapshot, before);
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(paymentActions(line).blocksCheckout, true);
        assert.equal(calls.some(({ method }) => method.startsWith("revolut_start")), false);
        if (!refund) {
            line.uiState.revolutMessage = false;
            assert.equal(await state.cancel(order, line), false);
            assert.equal(errors.at(-1), "environment_blocked");
            assert.deepEqual(line.uiState.revolutSnapshot, before);
        }
    }
});

test("slow start and poll keep the same sale locked and clear feedback on completion", async () => {
    const start = deferred();
    const poll = deferred();
    const { state, order, line, calls, clock } = fixture({
        call(method) {
            if (method === "revolut_start_payment") return start.promise;
            if (method === "revolut_poll_payment") return poll.promise;
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    for (const step of [start, poll]) {
        assert.ok(!line.uiState.revolutSlowCheck);
        clock.advance(3000);
        await tick();
        assert.equal(line.uiState.revolutSlowCheck, true);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        assert.equal(paymentActions(line).canDelete, false);
        step.resolve(step === start
            ? { operation_id: 91, state: "pending" }
            : { operation_id: 91, state: "verified", payment_id: "pay-91", order_id: "rev-91" });
        await tick();
        assert.equal(line.uiState.revolutSlowCheck, false);
        clock.advance(1000);
        await tick();
    }
    assert.equal(await request, true);
    assert.deepEqual(calls.map(({ method }) => method),
        ["revolut_find_payment", "revolut_start_payment", "revolut_poll_payment"]);
});

test("interrupted provider reads keep polling without allowing cash or a second charge", async () => {
    let polls = 0;
    const { state, order, line, errors, clock, calls } = fixture({
        call(method) {
            if (method === "revolut_start_payment") return { operation_id: 92, state: "pending" };
            if (method === "revolut_poll_payment") {
                return ++polls === 1
                    ? { operation_id: 92, state: "unresolved", local_outcome: "interrupted",
                        payment_intent_id: "intent-92", order_id: "rev-92", retry_safe: false }
                    : { operation_id: 92, state: "verified", payment_id: "pay-92", order_id: "rev-92" };
            }
            return false;
        },
    });
    const request = state.request(order, line);
    await tick();
    clock.advance(1000);
    await tick();
    assert.deepEqual(errors, []);
    assert.equal(orderActions(order).blocksCheckout, true);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    assert.equal(paymentActions(line).canDelete, false);
    clock.advance(1000);
    assert.equal(await request, true);
    assert.equal(line.transaction_id, "pay-92");
    assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
});

for (const method of ["revolut_poll_payment", "revolut_cancel_payment", "revolut_mark_timeout"]) {
    test(`${method} retries serialization failures only for the original operation`, async () => {
        let attempts = 0;
        const { state, order, line, calls, errors, clock } = fixture({
            call(rpc) {
                if (rpc === method && ++attempts === 1) {
                    throw { data: { name: "psycopg2.errors.SerializationFailure" } };
                }
                if (method === "revolut_mark_timeout") return { operation_id: 93, state: "pending" };
                return { operation_id: 93, state: "verified", payment_id: "pay-93", order_id: "rev-93" };
            },
        });
        state.remember(line, { operation_id: 93, state: "pending" });
        const cancel = method === "revolut_cancel_payment";
        const timeout = method === "revolut_mark_timeout";
        const request = cancel ? state.cancel(order, line) : state.request(order, line);
        await tick();
        if (timeout) {
            clock.advance(60000);
            await tick();
        }
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        clock.advance(1000);
        await tick();
        assert.equal(attempts, 2);
        assert.deepEqual(calls.filter((call) => call.method === method).map(({ args }) => args),
            Array(2).fill([[7], 93, order.uuid, line.uuid]));
        assert.equal(await request, !cancel && !timeout);
        assert.equal(orderActions(order).blocksCheckout, timeout);
        assert.equal(line.transaction_id, timeout ? false : "pay-93");
        assert.deepEqual(errors, timeout ? ["timed_out"] : []);
    });
}

for (const rpc of ["revolut_start_payment", "revolut_poll_payment"]) {
    test(`${rpc} deadlocks stay guarded with bounded reads and no repeated start`, async () => {
        const { state, order, line, calls, errors, clock } = fixture({
            call(method) {
                if (method === rpc) throw { data: { name: "psycopg2.errors.DeadlockDetected" } };
                return method === "revolut_start_payment" ? { operation_id: 96, state: "pending" } : false;
            },
        });
        const request = state.request(order, line);
        for (const delay of [1000, 250, 500]) {
            await tick();
            clock.advance(delay);
        }
        assert.equal(await request, false);
        assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
        assert.equal(calls.filter(({ method }) => method === "revolut_poll_payment").length,
            rpc === "revolut_poll_payment" ? 3 : 0);
        assert.deepEqual(errors, ["interrupted"]);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        assert.equal(orderActions(order).blocksCheckout, true);
        assert.equal(paymentActions(line).canDelete, false);
    });
}

test("unconfirmed cancellation neither announces cancellation nor releases the payment", async () => {
    const { state, line, order, errors } = fixture({
        call: () => ({ operation_id: 94, state: "cancelled", retry_safe: false }),
    });
    state.remember(line, { operation_id: 94, state: "pending" });
    assert.equal(await state.cancel(order, line), false);
    assert.deepEqual(errors, ["unresolved"]);
    assert.equal(paymentOutcome(line), "unresolved");
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(orderActions(order).blocksAlternativeTender, true);
    assert.equal(orderActions(order).blocksCheckout, true);
});

// Exercise the actual PaymentScreen override with native deletion's line lookup.
function deletionScreen(order) {
    const source = readFileSync(new URL("../src/app/payment_revolut.js", import.meta.url), "utf8");
    const method = source.slice(source.indexOf("    async sendPaymentCancel(line,"),
        source.indexOf("    async sendForceDone("));
    const patch = new Function("paymentActions", "isRevolut", "isRevolutRefund", "toRaw",
        `return { ${method} };`)(paymentActions, isRevolut, isRevolutRefund, (record) => record);
    Object.setPrototypeOf(patch, {
        deletePaymentLine(uuid) {
            const target = this.paymentLines.find((line) => line.uuid === uuid);
            assert.ok(target.payment_method_id);
            this.paymentLines.splice(this.paymentLines.indexOf(target), 1);
        },
    });
    return { currentOrder: order, get paymentLines() { return this.currentOrder.payment_ids; },
        pos: { paymentTerminalInProgress: true },
        sendPaymentCancel: patch.sendPaymentCancel, deletePaymentLine: patch.deletePaymentLine };
}

for (const action of ["check", "cancel", "remove"]) {
    test(`saved sale ${action} never announces an unconfirmed negative as final`, async () => {
        for (const outcome of ["declined", "failed", "cancelled"]) {
            const existing = {
                recovery_status: "existing_operation", operation_id: 99,
                state: outcome, provider_state: outcome, retry_safe: false,
            };
            const { state, order, line, errors, calls } = savedUnstarted({
                recoverPayment: async () => existing,
                removeRecoveredPayment: async () => existing,
            });
            if (action === "check") {
                await state.request(order, line, { checkOnly: true });
            } else if (action === "cancel") {
                await state.screenCancel(order, line, () => {}, () => {});
            } else {
                await state.removeRecoveredPayment(order, line);
            }
            assert.deepEqual(errors, ["unresolved"]);
            assert.equal(paymentOutcome(line), "unresolved");
            assert.equal(paymentActions(line).retrySafe, false);
            assert.equal(paymentActions(line).canDelete, false);
            assert.equal(orderActions(order).blocksAlternativeTender, true);
            assert.ok(calls.every(({ method }) => method === "revolut_find_payment"));
        }
    });
}

test("reopened sale keeps a card decline visible after cancel until the intent closes", async () => {
    const pending = { operation_id: 100, state: "pending", retry_safe: false };
    const { state, order, line, calls, errors } = savedUnstarted({
        call(method) {
            if (method === "revolut_find_payment") return { ...pending, provider_state: "processing" };
            if (method === "revolut_cancel_payment") return { ...pending, provider_state: "declined" };
            if (method === "revolut_poll_payment") {
                return { ...pending, state: "declined", provider_state: "declined", retry_safe: true };
            }
        },
    });
    line.payment_method_id.payment_terminal = { paymentState: state };
    await deletionScreen(order).deletePaymentLine(line.uuid);
    assert.equal(line.payment_status, "retry");
    assert.deepEqual(errors, ["declined_pending"]);
    assert.equal(paymentOutcome(line), "declined_pending");
    assert.equal(paymentActions(line).retrySafe, false);
    assert.equal(paymentActions(line).canDelete, false);
    assert.equal(orderActions(order).blocksAlternativeTender, true);

    await state.request(order, line, { checkOnly: true });
    assert.deepEqual(errors, ["declined_pending", "declined"]);
    assert.equal(paymentOutcome(line), "declined");
    assert.equal(paymentActions(line).retrySafe, true);
    assert.equal(paymentActions(line).canDelete, true);
    assert.equal(orderActions(order).blocksAlternativeTender, false);
    assert.deepEqual(calls.map(({ method }) => method), [
        "revolut_find_payment", "revolut_cancel_payment", "revolut_poll_payment",
    ]);
});

test("stale delete after cancellation is harmless and ordinary payments remain removable", async () => {
    const { order, line } = fixture();
    const cash = { uuid: "cash", payment_method_id: {} };
    order.payment_ids = [cash];
    const screen = deletionScreen(order);
    await screen.deletePaymentLine(line.uuid);
    assert.deepEqual(order.payment_ids, [cash]);
    await screen.deletePaymentLine(cash.uuid);
    assert.deepEqual(order.payment_ids, []);
});

for (const direct of [true, false]) {
    for (const replace of [true, false]) {
        test(`${direct ? "Cancel" : "Delete"} removes only the original line after ${replace ? "replacement" : "confirmation"}`, async () => {
            const response = deferred();
            const { state, order, line, calls } = fixture({ call: () => response.promise });
            line.payment_method_id.payment_terminal = { paymentState: state };
            state.remember(line, { operation_id: 95, state: "pending" });
            const screen = deletionScreen(order);
            const action = direct ? screen.sendPaymentCancel(line) : screen.deletePaymentLine(line.uuid);
            await tick();
            assert.deepEqual(calls.map(({ method }) => method), ["revolut_cancel_payment"]);
            const replacement = { ...line, payment_status: "pending", uiState: {} };
            if (replace) order.payment_ids = [replacement];
            response.resolve({ operation_id: 95, state: "cancelled", retry_safe: true });
            await action;
            assert.equal(screen.pos.paymentTerminalInProgress, false);
            assert.deepEqual(order.payment_ids, replace ? [replacement] : []);
        });
    }
}

for (const cancel of [true, false]) {
    test(`reloaded ${cancel ? "Cancel" : "Check status"} shows progress during both lookup and recovery`, async () => {
        const lookup = deferred();
        const recovery = deferred();
        const { state, order, line, calls, clock } = savedUnstarted({
            call: () => lookup.promise,
            recoverPayment: () => recovery.promise,
        });
        const action = cancel ? state.screenCancel(order, line, () => {}, () => {})
            : state.request(order, line, { checkOnly: true });
        for (const step of [lookup, recovery]) {
            await tick();
            assert.equal(line.uiState.revolutSlowCheck, false);
            clock.advance(3000);
            await tick();
            assert.equal(line.uiState.revolutSlowCheck, true);
            assert.equal(paymentProgress(line).checking, true);
            assert.equal(orderActions(order).blocksAlternativeTender, true);
            assert.equal(paymentActions(line).canDelete, false);
            step.resolve(step === lookup ? false : unstartedProof);
        }
        assert.equal(await action, cancel);
        assert.equal(line.uiState.revolutSlowCheck, false);
        assert.deepEqual(calls.map(({ method }) => method), ["revolut_find_payment"]);
    });
}

for (const amount of [12.34, 5]) {
    for (const conflict of ["revolut_start_refund", "revolut_poll_refund"]) {
        test(`${conflict} conflict keeps a ${amount === 5 ? "partial" : "full"} refund locked without replay`, async () => {
            const { state, order, line, calls, clock, errors } = fixture({
                refund: true,
                chooseAllocation: async () => ({ operationId: 10, amount }),
                call(method) {
                    if (method === "revolut_refund_sources") return [{ operation_id: 10, remaining_minor: 1234 }];
                    if (method === conflict) throw { data: { name: "psycopg2.errors.SerializationFailure" } };
                    if (method === "revolut_start_refund") return { operation_id: 97, state: "pending" };
                    return false;
                },
            });
            const request = state.request(order, line);
            await tick();
            clock.advance(1000);
            assert.equal(await request, false);
            assert.equal(line.amount, -amount);
            assert.equal(calls.filter(({ method }) => method === "revolut_start_refund").length, 1);
            assert.equal(calls.filter(({ method }) => method === conflict).length, 1);
            assert.deepEqual(errors, ["interrupted"]);
            assert.equal(orderActions(order).blocksAlternativeTender, true);
            assert.equal(orderActions(order).blocksCheckout, true);
            assert.equal(paymentActions(line).canDelete, false);
            assert.equal(paymentActions(line).retrySafe, false);
        });
    }
}

for (const providerState of ["declined", "failed", "cancelled"]) {
    test(`an open terminal with a ${providerState} payment keeps checking until late success`, async () => {
        let polls = 0;
        const { state, order, line, calls, errors, clock } = fixture({
            call(method) {
                if (method === "revolut_start_payment") return { operation_id: 98, state: "pending" };
                if (method !== "revolut_poll_payment") return false;
                return ++polls === 1
                    ? { operation_id: 98, state: "pending", provider_state: providerState, retry_safe: false }
                    : { operation_id: 98, state: "verified", payment_id: "pay-98", order_id: "order-98" };
            },
        });
        const request = state.request(order, line);
        await tick();
        clock.advance(1000);
        await tick();
        assert.deepEqual(paymentProgress(line), {
            received: false, declined: providerState === "declined", checking: true,
        });
        assert.deepEqual(errors, []);
        assert.equal(paymentActions(line).retrySafe, false);
        assert.equal(paymentActions(line).canDelete, false);
        assert.equal(orderActions(order).blocksAlternativeTender, true);
        assert.equal(orderActions(order).blocksCheckout, true);
        clock.advance(1000);
        assert.equal(await request, true);
        assert.equal(line.transaction_id, "pay-98");
        assert.equal(calls.filter(({ method }) => method === "revolut_start_payment").length, 1);
    });
}

test("capture remains visible during an interrupted tip report and slow checks", () => {
    const { state, line } = fixture();
    state.remember(line, { operation_id: 99, state: "unresolved", awaiting_tip_details: true });
    assert.deepEqual(paymentProgress(line), { received: true, declined: false, checking: true });
    state.remember(line, { operation_id: 99, state: "pending", awaiting_tip_details: true });
    assert.deepEqual(paymentProgress(line), { received: true, declined: false, checking: false });
    line.uiState.revolutSlowCheck = true;
    assert.deepEqual(paymentProgress(line), { received: true, declined: false, checking: true });
});
