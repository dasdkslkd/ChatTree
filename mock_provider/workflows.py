"""供 mock provider 集成测试执行的确定性 workflow 脚本。

这些脚本只描述 workflow 对 mock 场景的调用；workflow 的真实执行仍由
``WorkflowManager``、JavaScript runner 与 runtime bridge 完成。这样测试既不
伪造 workflow 事件，也不把上游行为散落在各个测试函数里。
"""

from __future__ import annotations


MOCK_WORKFLOW_SCRIPTS: dict[str, str] = {
    "success": """
export default async function workflow(ctx) {
  await ctx.log('mock workflow started', { source: 'mock' });
  const child = await ctx.phase('invoke_mock_agent', async () =>
    ctx.agent('test_sleep sleep={sleep}', {
      agentType: 'workflow-worker',
      permission_mode: 'auto_approve'
    })
  );
  return { child_content: child.content };
}
""",
    "provider_failure": """
export default async function workflow(ctx) {
  return ctx.phase('invoke_failing_mock_agent', async () => {
    await ctx.agent('test_sleep sleep={sleep}', {
      agentType: 'workflow-worker',
      permission_mode: 'auto_approve'
    });
    const child = await ctx.agent('test6 fail_first=99', {
      agentType: 'workflow-worker',
      permission_mode: 'auto_approve'
    });
    if (child.status !== 'failed') {
      throw new Error(`expected failed mock child, got ${child.status}`);
    }
    throw new Error('mock provider child failed');
  });
}
""",
    "cancel": """
export default async function workflow(ctx) {
  return ctx.phase('wait_for_mock_agent', async () =>
    ctx.agent('test_sleep sleep={sleep}', {
      agentType: 'workflow-worker',
      permission_mode: 'auto_approve'
    })
  );
}
""",
}
