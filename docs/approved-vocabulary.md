# 사용자가 승인한 고유명사

Jarvis 작업 폴더의 `config/approved_vocabulary.json`을 UTF-8로 저장합니다. 다음 예시는 사용자가 직접 ‘별마루’를 ‘서울역’으로 승인한 경우입니다.

```json
[{"alias": "별마루", "target": "서울역", "approved": true}]
```

같은 작업 폴더에서 다음 명령으로 다음 실행의 입력 해석을 확인합니다.

```powershell
python -B -c "from jarvis.voice.user_vocabulary import normalize_stt_text; print(normalize_stt_text('별마루 근처').normalized_text)"
```

기대 출력은 `서울역 근처`입니다. 한글 2~24자로 된 독립된 단어만 일치합니다. 기본 코드에서 허용한 고유명사만 대상입니다. 기존 표현과 겹치거나 동일 표현에 여러 대상이 지정되면 해당 표현을 건너뜁니다. 개별 항목의 `approved`를 `false`로 바꾸거나 항목을 삭제하면 다음 입력부터 적용이 해제됩니다. 이 파일에는 직접 입력한 설정만 저장됩니다. 승인 대상은 이름 표기이며 실행 권한은 기존 처리 경로에서 판단합니다.
