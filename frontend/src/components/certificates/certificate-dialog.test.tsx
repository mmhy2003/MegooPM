import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { certificates, dnsCredentials, tasks } from "@/lib/api";
import { CertificateDialog } from "@/components/certificates/certificate-dialog";

async function fillHttp01(user: ReturnType<typeof userEvent.setup>) {
  await user.type(document.getElementById("le-name") as HTMLElement, "app");
  await user.type(document.getElementById("le-domains") as HTMLElement, "app.example.com{Enter}");
}
const done = (result: unknown) => ({ task_id: "t1", status: "SUCCESS", ready: true, result, error: null });

describe("CertificateDialog", () => {
  beforeEach(() => {
    vi.spyOn(dnsCredentials, "list").mockResolvedValue([]);
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("loads saved DNS credentials when opened and hides the picker for HTTP-01", async () => {
    render(<CertificateDialog open onOpenChange={() => {}} onSaved={() => {}} />);
    await waitFor(() => expect(dnsCredentials.list).toHaveBeenCalledTimes(1));
    expect(screen.queryByLabelText("DNS credentials")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Challenge")).toBeInTheDocument();
  });

  describe("Test (staging)", () => {
    it("shows a passed staging test with its domains and saves nothing", async () => {
      const user = userEvent.setup();
      const test = vi
        .spyOn(certificates, "testLetsEncrypt")
        .mockResolvedValue({ task_id: "t1", task_status: "PENDING" });
      const request = vi.spyOn(certificates, "requestLetsEncrypt");
      vi.spyOn(tasks, "get").mockResolvedValue(
        done({ ok: true, simulated: false, challenge: "http-01", domain_names: ["app.example.com"], error: null }),
      );
      render(<CertificateDialog open onOpenChange={() => {}} onSaved={() => {}} />);
      await fillHttp01(user);
      await user.click(screen.getByRole("button", { name: "Test (staging)" }));
      expect(await screen.findByText("Staging test passed")).toBeInTheDocument();
      // The domain is also a chip in the input: look for it in the result box.
      const box = screen.getByRole("status");
      expect(within(box).getByText(/app\.example\.com/)).toBeInTheDocument();
      expect(within(box).getByText(/Nothing was saved/)).toBeInTheDocument();
      expect(test).toHaveBeenCalledWith({
        name: "app",
        domain_names: ["app.example.com"],
        challenge: "http-01",
        account_email: null,
        dns_credential_id: null,
      });
      expect(request).not.toHaveBeenCalled();
    });

    it("shows Let's Encrypt's message per domain when the test fails", async () => {
      const user = userEvent.setup();
      vi.spyOn(certificates, "testLetsEncrypt").mockResolvedValue({ task_id: "t1", task_status: "PENDING" });
      vi.spyOn(tasks, "get").mockResolvedValue(
        done({
          ok: false,
          simulated: false,
          challenge: "http-01",
          domain_names: ["app.example.com", "www.example.com"],
          error:
            "app.example.com: 203.0.113.10: Invalid response: 404\nwww.example.com: DNS problem: NXDOMAIN",
        }),
      );
      render(<CertificateDialog open onOpenChange={() => {}} onSaved={() => {}} />);
      await fillHttp01(user);
      await user.type(document.getElementById("le-domains") as HTMLElement, "www.example.com{Enter}");
      await user.click(screen.getByRole("button", { name: "Test (staging)" }));
      expect(await screen.findByText("Staging test failed")).toBeInTheDocument();
      expect(screen.getByText("app.example.com: 203.0.113.10: Invalid response: 404")).toBeInTheDocument();
      expect(screen.getByText("www.example.com: DNS problem: NXDOMAIN")).toBeInTheDocument();
    });

    it("disables the fields, Test and Request while a test runs, but not Cancel", async () => {
      const user = userEvent.setup();
      vi.spyOn(certificates, "testLetsEncrypt").mockReturnValue(new Promise(() => {}));
      render(<CertificateDialog open onOpenChange={() => {}} onSaved={() => {}} />);
      await fillHttp01(user);
      await user.click(screen.getByRole("button", { name: "Test (staging)" }));
      expect(await screen.findByRole("button", { name: "Testing…" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Request certificate" })).toBeDisabled();
      expect(document.getElementById("le-name")).toBeDisabled();
      expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    });

    it("hides the result once the domains no longer match what was tested", async () => {
      const user = userEvent.setup();
      vi.spyOn(certificates, "testLetsEncrypt").mockResolvedValue({ task_id: "t1", task_status: "PENDING" });
      vi.spyOn(tasks, "get").mockResolvedValue(
        done({ ok: true, simulated: false, challenge: "http-01", domain_names: ["app.example.com"], error: null }),
      );
      render(<CertificateDialog open onOpenChange={() => {}} onSaved={() => {}} />);
      await fillHttp01(user);
      await user.click(screen.getByRole("button", { name: "Test (staging)" }));
      expect(await screen.findByText("Staging test passed")).toBeInTheDocument();
      await user.type(document.getElementById("le-domains") as HTMLElement, "www.example.com{Enter}");
      expect(screen.queryByText("Staging test passed")).toBeNull();
    });

    it("requests the certificate without a test", async () => {
      const user = userEvent.setup();
      const test = vi.spyOn(certificates, "testLetsEncrypt");
      vi.spyOn(certificates, "requestLetsEncrypt").mockResolvedValue({
        certificate: { name: "app" },
        task_id: "t2",
        task_status: "PENDING",
      } as never);
      const onSaved = vi.fn();
      render(<CertificateDialog open onOpenChange={() => {}} onSaved={onSaved} />);
      await fillHttp01(user);
      await user.click(screen.getByRole("button", { name: "Request certificate" }));
      await waitFor(() => expect(onSaved).toHaveBeenCalledWith({ taskId: "t2", label: "Issuing “app”" }));
      expect(test).not.toHaveBeenCalled();
    });
  });
});
