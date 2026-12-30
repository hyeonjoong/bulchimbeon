# bulchimbeon (불침번)

사람 없이 돌아가는 에이전트 작업 하나를 감싸고, 정말 일을 했는지 판정합니다.

cron이나 launchd로 돌린 에이전트는 "로그인하지 못했습니다"라고 답하고 얌전히 끝나도 종료 코드가 0입니다. 스케줄러에게는 성공입니다. 한 연구에서는 실패한 실행 가운데 스스로 성공했다고 말한 비율이 tau2-bench 세 분야 중 두 분야에서 45~48%, 나머지 한 분야에서 3%, 상태를 직접 보고한 AppWorld 코딩 에이전트에서 75.8%였습니다([arXiv 2606.09863](https://arxiv.org/abs/2606.09863)).

불침번은 다른 모델에게 묻지 않습니다. 끝난 뒤 무엇이 참이어야 하는지 TOML 파일에 적어 두면 프로그램이 확인합니다.

```text
$ bulchimbeon run export
export: failed: sales.csv does not exist; the answer sounds like "could not": I couldn't complete the export. I only have file Read and Write tools
  12 s, $0.0016, 1 try
```

Claude Haiku로 실제 돌린 결과입니다(작업 이름만 바꿈). `claude -p`는 이 실행을 오류 없음(`"is_error": false`)으로 보고했습니다.

## 시작하기

```bash
pip install git+https://github.com/hyeonjoong/bulchimbeon
```

```bash
bulchimbeon new export
```

`~/.bulchimbeon/jobs/export.toml`에 설명이 달린 예시가 생깁니다. 고친 다음 확인하고 돌립니다.

```bash
bulchimbeon check export
```

```bash
bulchimbeon run export
```

`check`는 에이전트를 부르지 않고 조건만 시험합니다. `bulchimbeon entry launchd export`는 스케줄러에 넣을 내용을 출력만 하고 설치하지 않습니다. `cron`과 `systemd`도 됩니다. 작업 파일에 `[schedule]`이 있어야 합니다.

## 확인하는 것

- 파일: 있는지, 비어 있지 않은지, 이번 실행에서 새로 썼는지, 크기, 들어 있어야 할 내용, JSON이나 CSV로 읽히는지, 몇 줄 이상인지
- 명령: 종료 코드 0으로 끝나는지
- 바뀌면 안 되는 파일과 폴더
- 답변의 문구: 로그인 필요, 권한 없음, 사용량 한도, 하지 못했다는 말(영어와 한국어 기본 제공). 이번 실행에서 새로운 내용으로 쓴 파일이 있고 파일과 명령 조건이 모두 맞으면 기본 문구는 실패가 아니라 메모로 남깁니다. 명령 조건만으로는 메모로 낮추지 않습니다. 실행 전에도 맞았을 수 있기 때문입니다. 내용이 실행 전과 같은 파일(시각만 바꾸거나 복사한 파일, 같은 결과를 다시 쓴 파일)도 증거로 치지 않고 메모를 남깁니다
- 시간, 비용, 출력 크기

같은 작업이 겹쳐 돌지 않게 잠그고, 시간이 다 되면 에이전트가 띄운 프로세스까지 끝냅니다. 네트워크 실패와 사용량 한도만 반복하며, 모델이 한 글자도 쓰기 전에 실패했다는 것이 출력으로 확인될 때만 합니다. 두 번 돌려도 괜찮은 작업이면 `safe = true`로 풀 수 있습니다. `bulchimbeon status`는 마지막으로 성공한 때와 밀린 작업을 보여 주고, 알림은 실패와 회복 때만 보냅니다.

## 한계

- 적어 둔 조건만 봅니다. 형식은 맞지만 내용을 지어낸 파일은 통과합니다. 옛 파일을 복사하기만 해도 답변에 문제가 없으면 메모만 남고 통과합니다. 내용은 `[[command]]`로 검사하세요.
- 비용은 끝난 뒤에 읽으므로 도중에 멈추지 못합니다. 멈추려면 Claude 명령에 `--max-budget-usd`를 넣으세요.
- 컴퓨터가 꺼져 있거나 잠들어 있으면 알리지 못합니다. 빠진 실행은 다음 실행과 `status`에서 드러납니다.
- 실제 사용량 한도와 시계 변경은 겪어 보지 못했고, 지어낸 자료로만 시험했습니다. 출력한 스케줄러 항목도 설치해서 돌려 보지는 않았습니다.
- 윈도우에서는 강제로 죽은 실행이 남긴 프로세스를 정리하지 못합니다.
- 실행 기록은 자동으로 지우지 않으며, 에이전트가 출력한 비밀값도 그대로 들어 있습니다. 로그와 알림에서는 흔한 형태의 키와 토큰만 가립니다.

자세한 설명은 [영어 README](https://github.com/hyeonjoong/bulchimbeon/blob/main/README.md), 설계 이유는 [기획서](https://github.com/hyeonjoong/bulchimbeon/blob/main/docs/planning.ko.md)에 있습니다. MIT 라이선스.
