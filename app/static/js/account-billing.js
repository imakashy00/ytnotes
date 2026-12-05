(() => {
  "use strict";
  const config = JSON.parse(document.getElementById("billing-config").textContent);
  const status = document.getElementById("billing-status");
  const buttons = Array.from(document.querySelectorAll("[data-billing-action], [data-buy-plan]"));
  let busy = false;
  let paddleReady = false;
  let checkoutCompleted = false;

  function announce(message, error = false) {
    status.textContent = message;
    status.setAttribute("role", error ? "alert" : "status");
    if (error) status.focus();
  }

  function setBusy(value) {
    busy = value;
    buttons.forEach((button) => {
      button.disabled = value || (button.hasAttribute("data-buy-plan") && !config.checkoutEnabled);
    });
    document.getElementById("page-account").setAttribute("aria-busy", String(value));
  }

  async function post(path, body) {
    const response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": config.csrfToken },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || response.redirected) {
      throw new Error(typeof data.detail === "string" ? data.detail : "Billing request failed. Reload your account and try again.");
    }
    return data;
  }

  function initializePaddle() {
    if (!config.checkoutEnabled || !window.Paddle) return;
    try {
      if (config.paddleEnvironment === "sandbox") Paddle.Environment.set("sandbox");
      else if (config.paddleEnvironment !== "production") throw new Error("Invalid billing environment");
      Paddle.Initialize({
        token: config.paddleClientToken,
        eventCallback(event) {
          if (event.name === "checkout.completed") {
            checkoutCompleted = true;
            announce("Checkout completed. Your subscription will appear once Paddle confirms it. Refresh account details shortly.");
            // Do not claim activation before the signed webhook arrives.
            setBusy(true);
          } else if (event.name === "checkout.closed") {
            setBusy(checkoutCompleted);
          } else if (event.name === "checkout.payment.failed" || event.name === "checkout.error") {
            announce("Checkout could not complete. Check your payment details in Paddle or close checkout to try again.", true);
          }
        },
      });
      paddleReady = true;
    } catch (_) {
      announce("Checkout is temporarily unavailable. Please refresh or contact support.", true);
    }
  }

  const confirmations = {
    pause: [
      "Pause subscription?",
      "Pausing takes effect immediately and removes subscription access until you resume. Your saved notes are not deleted.",
      "Pause subscription",
    ],
    resume: [
      "Resume subscription?",
      "Resuming starts a new billing period and Paddle may charge your saved payment method immediately at your subscription rate, plus applicable taxes. Confirm only if you want to restart paid billing now.",
      "Resume subscription",
    ],
    cancel: [
      "Cancel subscription?",
      config.subscriptionStatus === "paused"
        ? "Your paused subscription will be canceled immediately. Your saved notes are not deleted."
        : "Your subscription will be canceled at the end of its current billing period. Your saved notes are not deleted.",
      "Cancel subscription",
    ],
    "cancel/undo": ["Keep your subscription?", "Remove the scheduled cancellation and continue billing under your existing terms.", "Keep subscription"],
  };

  buttons.forEach((button) =>
    button.addEventListener("click", () => {
      if (busy) return;
      const plan = button.dataset.buyPlan;
      if (plan) {
        if (!paddleReady) {
          announce("Checkout could not load. Please refresh or check your connection.", true);
          return;
        }
        setBusy(true);
        announce("Preparing secure checkout…");
        post("/billing/checkout", { plan })
          .then((data) => {
            Paddle.Checkout.open({ transactionId: data.transaction_id, settings: { displayMode: "overlay", allowLogout: false } });
            announce("Review pricing and terms in Paddle checkout before paying.");
          })
          .catch((error) => {
            setBusy(false);
            announce(error.message, true);
          });
        return;
      }
      const action = button.dataset.billingAction;
      const [title, description, confirmLabel] = confirmations[action];
      window.openConfirmationDialog({
        title,
        description,
        confirmLabel,
        confirmTone: action === "cancel" ? "danger" : "neutral",
        onConfirm: async () => {
          if (busy) return;
          setBusy(true);
          announce("Updating subscription…");
          try {
            const body = action === "resume" ? { on_resume: "start_new_billing_period" } : undefined;
            const result = await post(`/billing/${action}`, body);
            announce(result.message);
            window.location.assign("/account");
          } catch (error) {
            setBusy(false);
            announce(error.message, true);
          }
        },
      });
    }),
  );
  initializePaddle();
})();
