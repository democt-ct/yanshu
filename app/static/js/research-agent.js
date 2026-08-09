document.addEventListener("DOMContentLoaded", () => {
    const form = document.getElementById("research-agent-form");
    const topic = document.getElementById("research-topic");
    const includeWeb = document.getElementById("agent-include-web");
    const maxSteps = document.getElementById("agent-max-steps");
    const submit = document.getElementById("research-agent-submit");
    const empty = document.getElementById("research-agent-empty");
    const loading = document.getElementById("research-agent-loading");
    const result = document.getElementById("research-agent-result");
    const error = document.getElementById("research-agent-error");

    function textElement(tag, value, className = "") {
        const element = document.createElement(tag);
        element.textContent = value || "—";
        if (className) element.className = className;
        return element;
    }

    function render(run) {
        if (run.error) {
            error.textContent = run.error;
            error.classList.remove("d-none");
        }
        document.getElementById("research-agent-meta").textContent =
            `${run.status} · ${run.total_ms ?? "—"} ms · ${run.id}`;

        const plan = document.getElementById("research-agent-plan");
        plan.replaceChildren(...(run.plan || []).map((item) => textElement("li", `${item.tool}：${item.purpose}`)));

        const steps = document.getElementById("research-agent-steps");
        steps.replaceChildren(...(run.steps || []).map((item) => {
            const row = document.createElement("div");
            row.className = "border rounded p-2 small d-flex justify-content-between gap-3";
            row.append(textElement("span", item.tool));
            row.append(textElement("span", `状态：${item.status}；结果：${item.result_count ?? item.evidence_count ?? "—"}`, "text-muted"));
            return row;
        }));

        const assessment = run.evidence_assessment || {};
        const level = document.getElementById("research-agent-evidence-level");
        const levelLabels = { high: "高", medium: "中", low: "低" };
        const levelClasses = { high: "text-bg-success", medium: "text-bg-warning", low: "text-bg-danger" };
        level.textContent = levelLabels[assessment.level] || "未评估";
        level.className = `badge ${levelClasses[assessment.level] || "text-bg-secondary"}`;

        const evidenceStats = [
            ["本地全文", assessment.private_full_text_documents],
            ["实验室 Wiki", assessment.lab_wiki_pages],
            ["公开摘要", assessment.public_abstracts],
            ["仅元数据", assessment.public_metadata_only],
        ];
        document.getElementById("research-agent-evidence-stats").replaceChildren(
            ...evidenceStats.map(([label, value]) => {
                const column = document.createElement("div");
                column.className = "col-6 col-md-3";
                const box = document.createElement("div");
                box.className = "border rounded p-2 text-center";
                box.append(textElement("div", value ?? 0, "fw-semibold"));
                box.append(textElement("div", label, "text-muted"));
                column.append(box);
                return column;
            }),
        );
        document.getElementById("research-agent-evidence-missing").replaceChildren(
            ...(assessment.missing || []).map((item) => textElement("li", item)),
        );

        document.getElementById("research-agent-report").textContent = run.report || "未生成综述。";
        const citations = document.getElementById("research-agent-citations");
        citations.replaceChildren(...(run.citations || []).map((item) => {
            const row = document.createElement("div");
            row.className = "list-group-item px-0 small";
            const evidenceLabels = {
                full_text: "全文",
                curated_summary: "Wiki 摘要",
                abstract: "论文摘要",
                metadata: "仅元数据",
            };
            const evidenceLabel = evidenceLabels[item.evidence_level] || "资料";
            const label = `[${item.number}] [${evidenceLabel}] ${item.title || "未命名资料"}`;
            if (item.url) {
                const link = document.createElement("a");
                link.href = item.url;
                link.textContent = label;
                link.target = "_blank";
                link.rel = "noopener noreferrer";
                row.append(link);
            } else {
                row.textContent = label;
            }
            return row;
        }));
    }

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!topic.value.trim()) return;
        submit.disabled = true;
        empty.classList.add("d-none");
        result.classList.add("d-none");
        error.classList.add("d-none");
        loading.classList.remove("d-none");
        try {
            const response = await fetch("/research-agent/run", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                credentials: "same-origin",
                body: JSON.stringify({
                    topic: topic.value.trim(),
                    include_web: includeWeb.checked,
                    max_steps: Number(maxSteps.value),
                }),
            });
            const body = await response.json();
            if (!response.ok) throw new Error(body.detail || "研究任务执行失败，请稍后重试。");
            render(body);
            result.classList.remove("d-none");
        } catch (requestError) {
            error.textContent = requestError.message;
            error.classList.remove("d-none");
            result.classList.remove("d-none");
        } finally {
            loading.classList.add("d-none");
            submit.disabled = false;
        }
    });
});
