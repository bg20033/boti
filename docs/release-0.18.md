# Boti 0.18 — RAM dhe disk me rezervë

Shkarkimi llogarit edhe një kopje të plotë për remux/fixup-in e FFmpeg, përveç burimit dhe rezervës për audio/segmente. Shuma korrigjohet nga progresi real. Para postprocesimit kontrollohet sërish hapësira; në mungesë vendi ruhet burimi dhe puna pret, pa kaluar në gabim dhe pa e mbushur diskun me një kopje të dytë. Checkpoint-i pas konvertimit shmang rezervimin e dyfishtë gjatë përgatitjes së audios pas rinisjes.

Shkarkimet e dështuara në fazën download, pa asnjë klip dhe pa detyra aktive, pastrohen pas 6 orësh (`failed_source_retention_hours`; 0 e çaktivizon), ose menjëherë kur disku është nën prag. Fshihen vetëm inputet/cache-t e menaxhuara. MP4-të dhe versionet e referuara, arkivat e workerave dhe `data/inbox` mbrohen. Një riprovim pas skadimit të cache-it e shkarkon burimin sërish. Punët e përfunduara vazhdojnë të përdorin opsionin e fshirjes nga 0.17.

Main-i nuk nis shkarkim, proxy ose prerje të re kur ka më pak se 2 GB RAM të lirë ose RAM-i arrin 90%. Puna rifillon me 0.5 GB rezervë shtesë dhe përqindje 5 pikë më të ulët. Detyrat aktive nuk ndërpriten. Rruga e analizës hapet te workerat e tjerë të aftë kur main-i s'ka RAM. Edhe heartbeat-et e workerave të vjetër me RAM total/përqindje përdoren për këtë kontroll.

Për AI kërkohet hapësirë rreth 6 GB për një model të ftohtë. Modeli tashmë i ngarkuar merret parasysh që PC-ja të mos bllokohet vetëm nga memoria e vet e rezervuar. Worker-i 0.18 raporton RAM të lirë dhe madhësinë e modelit rezident; jepet përparësi stabilitetit te workerat e vjetër që s'e raportojnë këtë të dhënë. Modeli lirohet para transkriptimit/renderimit dhe pas 30 sekondash pa përdorim. Madhësia e kontekstit dhe pragu i cilësisë ruhen; batch-i i prompt-it ulet në 128 për të kufizuar kulmin e memories.

Pamjet paraprake të panelit shkarkohen nga memoria kur dalin nga pamja, kur ndërrohet lista ose kur skeda fshihet. Videoja që po luhet nuk hiqet vetëm nga lëvizja poshtë faqes.

Konfigurimi i këtij main-i: 1 VOD aktiv, 4 detyra të përgatitura për fazë dhe 10 GB rezervë disku. Kufijtë e RAM-it gjenden në Konfigurim. Aplikacionet e tjera, si Chrome/Terminal, mund të konsumojnë RAM jashtë kontrollit të Botit; mbrojtja e Botit nuk i mbyll ato.

Përditësimi në W1/W2: `git pull --ff-only`, `uv sync --extra worker`, pastaj `systemctl --user restart boti-worker-pc-1.service` ose `boti-worker-pc-2.service`.
