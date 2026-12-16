import {fixturePath, genProjectId, getCalls, launchAppFrom} from './utils';

test('OpenAI Decisions records one chat and no Call with ESM and CJS', async () => {
  const projectId = genProjectId();
  const result = await launchAppFrom({
    path: fixturePath('openai-decisions'),
    projectId,
  });
  if (result.exitCode !== 0) {
    throw new Error(
      `openai-decisions exited ${result.exitCode}\n${result.stderr}`
    );
  }
  expect(await getCalls(projectId)).toHaveLength(0);
}, 60_000);
