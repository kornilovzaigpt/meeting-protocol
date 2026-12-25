# Искусственный пример (не запись настоящего совещания)

Из корня репозитория запустите в одной строке:

```powershell
python tools/asr_quality.py --reference tools/examples/asr-quality/gold.srt --candidate good=tools/examples/asr-quality/candidate-good.srt --candidate wrong=tools/examples/asr-quality/candidate-wrong.srt --critical-fields tools/examples/asr-quality/facts.json --speaker-map tools/examples/asr-quality/speakers.json --out report.json
```

Контрольный результат: оба кандидата имеют 100% временного покрытия и одинаково верные метки спикеров. У первого 4 из 4 критических фактов, у второго только 1 из 4, поскольку пропущено отрицание, изменены количество и срок. Файлы созданы специально для проверки вычисления метрик. Это не результаты работы ASR.
