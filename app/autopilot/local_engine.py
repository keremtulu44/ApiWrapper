"""Yerel (Max'sız) sistematik karar motoru.

`max` karar motoru kökten kaldırıldığında da otopilot koşusunun sürmesi için
aşamaları, kontrol listelerini ve kanıt ölçütlerini **yerelde** uygular. Hiçbir
ağ isteği, hiçbir LLM çağrısı yapmaz: kararlar proje fikri, aşama, geçen tur
sayısı ve Agent'ın ürettiği kanıttan deterministik olarak üretilir.

Neden gerekli
-------------
Kullanıcı sözleşmesi (2026-12): "bedava API / ajan yürürken basit bir sorundan
durmasın" ve "max olayı kökten iptal edildi, o yok artık". Dış bir karar
motoruna bağımlılık; 429, boş yanıt, model adı bulunamaması gibi **basit**
sorunlarda koşuyu tamamen durduruyordu. Bu motor o bağımlılığı kaldırır.

Tasarım
-------
* **Beş aşama** (`PHASES`): vizyon/çekirdek → yaratıcı derinlik → deneyim/cila →
  doğrulama/sunucu → kabul. Her aşamanın hedefi, yapılacakları ve kanıt
  anahtarları vardır.
* **Kanıt temelli ilerleme**: Agent'ın metni/araç kanıtı aşamanın anahtarlarını
  içeriyorsa aşama tamamlanır; içermiyorsa aşama **zaman aşımlı** ilerler
  (sonsuz döngü yok: her aşamanın tur bütçesi var).
* **Aşama geçişi = hedef kabulü** (`HEDEF_TAMAM`): kullanıcı Telegram'da
  "✅ Hedef N kabul edildi" mesajını görür; yeni hedef bir sonraki aşamadır.
  Onay beklenmez (tutarlı evrim ilkesi).
* **Bitiş**: son aşama tamamlandı ve tur bütçesi dolduysa `TAMAMLANDI`; aksi
  hâlde koşu devam eder. Motor asla `TAKILDI` üretmez: "takıldı" demek yerine
  görevi küçültür.
* **Hafıza**: her kararda işaretli kontrol listesi (`- [x]`) döner; bu liste
  koşu durumunda `memory_summary` olarak saklanır ve `/durum` kartında görünür.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.autopilot.max_bridge import MaxBridge, MaxBridgeError
from app.autopilot.prompts import MaxDecision

#: Aşama sırası — `AutopilotRunState.current_phase` ile aynı adları kullanır.
PHASE_ORDER: tuple[str, ...] = (
    "1_VIZYON_VE_CEKIRDEK",
    "2_YARATICI_DERINLIK",
    "3_DENEYIM_VE_CILA",
    "4_DOGRULAMA_VE_SUNUCU",
    "5_KABUL",
)


@dataclass(frozen=True, slots=True)
class PhaseSpec:
    """Tek bir aşamanın yerel tanımı (hedef + yapılacaklar + kanıt)."""

    key: str
    emoji: str
    title: str
    goal: str
    objectives: tuple[str, ...]
    evidence_keys: tuple[str, ...]
    #: Aşamanın en az kaç turda ele alınacağı (kanıt erken gelse bile).
    min_turns: int = 1


PHASES: tuple[PhaseSpec, ...] = (
    PhaseSpec(
        key="1_VIZYON_VE_CEKIRDEK",
        emoji="🧭",
        title="Vizyon & çekirdek",
        goal="Projenin çalışan çekirdek akışını kur ve gerçekten çalıştığını kanıtla",
        objectives=(
            "Çalışma dizinini incele: mevcut dosyalar, paket yöneticisi, çalıştırma komutu.",
            "Projenin tek cümlelik vaadini yaz ve onu karşılayan en küçük çalışan akışı kur.",
            "Uygulamayı çalıştır; gerçek çıktısını (HTTP yanıtı ya da terminal çıktısı) göster.",
            "Uydurma (placeholder) veri yerine gerçek başlangıç verisi kullan.",
        ),
        evidence_keys=(
            "çalıştı",
            "calisti",
            "200",
            "listening",
            "uvicorn",
            "npm run dev",
            "sunucu",
            "server",
        ),
    ),
    PhaseSpec(
        key="2_YARATICI_DERINLIK",
        emoji="🎨",
        title="Yaratıcı derinlik",
        goal="Ürüne özgün bir imza yetenek ve gerçek (kalıcı) veri katmanı ekle",
        objectives=(
            "Ürünü sıradan şablondan ayıran tek bir imza özellik seç ve uygula.",
            "Veri katmanını gerçek ve kalıcı hâle getir (dosya/DB/API; sabit dizi değil).",
            "Ana kullanıcı senaryosunu uçtan uca çalıştır ve sonucu göster.",
            "Yeni yeteneğin kenar durumlarını (boş, hatalı, çok büyük girdi) ele al.",
        ),
        evidence_keys=(
            "eklendi",
            "veritabanı",
            "veritabani",
            "sqlite",
            "json dosya",
            "api",
            "endpoint",
            "kaydedildi",
        ),
        min_turns=2,
    ),
    PhaseSpec(
        key="3_DENEYIM_VE_CILA",
        emoji="✨",
        title="Deneyim & cila",
        goal="Arayüz ve akış deneyimini profesyonel seviyeye çıkar",
        objectives=(
            "Boş durum, yükleniyor, hata ve başarı ekranlarını gerçek içerikle yaz.",
            "Mobil/masaüstü hiyerarşisini ve klavye kullanılabilirliğini düzelt.",
            "Tutarlı tipografi, boşluk, renk ve durum geri bildirimi uygula.",
            "Yavaş/başarısız ağ senaryosunda kullanıcıya anlaşılır mesaj ver.",
        ),
        evidence_keys=(
            "boş durum",
            "bos durum",
            "loading",
            "yükleniyor",
            "hata mesajı",
            "responsive",
            "mobil",
            "aria",
        ),
        min_turns=2,
    ),
    PhaseSpec(
        key="4_DOGRULAMA_VE_SUNUCU",
        emoji="🧪",
        title="Doğrulama & sunucu",
        goal="Otomatik testler ve canlı sunucu kanıtıyla teslimi sağlamlaştır",
        objectives=(
            "Ana senaryolar için otomatik test yaz; çalıştır ve çıktısını göster.",
            "Uygulamayı 0.0.0.0 üzerinde çalışır bırak; gerçek HTTP yanıtını doğrula.",
            "Regresyon riski taşıyan yerleri (kayıt/yükleme/silme) tekrar dene.",
            "Bulduğun her hatayı kök nedeniyle düzelt; geçici susturma yapma.",
        ),
        evidence_keys=(
            "exit_code=0",
            "pytest",
            "test geçti",
            "test gecti",
            "passed",
            "0.0.0.0",
            "curl",
            "http 200",
        ),
        min_turns=2,
    ),
    PhaseSpec(
        key="5_KABUL",
        emoji="🏁",
        title="Kabul & teslim",
        goal="Teslim raporunu yaz ve her iddiayı kanıtla eşleştir",
        objectives=(
            "Ne yapıldı / nasıl çalıştırılır / hangi komutla doğrulanır: üç bölüm yaz.",
            "Her iddia için kanıt (komut çıktısı, HTTP yanıtı, test sonucu) ver.",
            "Bilinen sınırları ve sıradaki en değerli adımı dürüstçe listele.",
            "Çalışan sunucuyu ve son doğrulamayı raporun sonunda tekrar teyit et.",
        ),
        evidence_keys=(
            "rapor",
            "teslim",
            "nasıl çalıştırılır",
            "nasil calistirilir",
            "kurulum",
            "readme",
        ),
    ),
)

#: Aşama tamamlanınca Agent'a verilen "kanıt özeti" satırı (durum dosyasına da girer).
_EVIDENCE_HINT = (
    "Kanıt zorunlu: her iddiadan sonra gerçek çıktıyı (komut sonucu, HTTP kodu, test "
    "özeti) göster. 'Yaptım' demek yetmez."
)

#: Tur = iş paketi. Kullanıcı şikâyeti (2026-12): "sistem 3-5 dakikalık işi 20
#: mesaja bölüyor, her turda tek küçük adım atıp duruyor". Bu blok ajanı bir
#: turda aşama hedefinin tamamını bitirmeye zorlar; mikro adımda durmayı yasaklar.
_WORK_PACKAGE_HINT = (
    "TUR SÖZLEŞMESİ — bu tur bir iş paketidir, tek komut değil:\n"
    "- Hedef 20-90 dakikalık gerçek iş: birden çok dosya yaz/düzenle, çalıştır, hatayı düzelt.\n"
    "- Uzun çalışmak serbest: 1-2 saatlik tek çalışma normaldir, süre doldu diye durma.\n"
    "- Yukarıdaki maddelerin TAMAMI bitmeden turu bitirme; 'sırada şu var' deyip durmak yasak.\n"
    "- Turda en az 3 somut değişiklik ve en az 1 doğrulama komutu "
    "(test/build/sunucu isteği) olsun.\n"
    "- Bir madde uzun sürüyorsa parçalayıp yeni tur istemek yerine aynı turda sürdür.\n"
    "- Turu bitirmeden kendini denetle: her madde için 'yapıldı + kanıt' var mı? Yoksa devam et."
)


def _normalize(text: str) -> str:
    """Kanıt aramasında büyük/küçük harf ve Türkçe i sorununu eşitler."""
    return (text or "").replace("İ", "i").replace("I", "ı").lower()


def _contains_any(text: str, keys: tuple[str, ...]) -> bool:
    haystack = _normalize(text)
    return any(_normalize(key) in haystack for key in keys)


def _shorten(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat[: limit - 1].rstrip() + "…" if len(flat) > limit else flat


class LocalDecisionEngine:
    """Aşama tabanlı, kanıt duyarlı yerel karar üreteci.

    Durum bilinçli olarak **küçüktür** (sayaçlar + tamamlanan aşamalar): koşu
    durumu diske yazılıp yeniden yüklendiğinde aşama `state.current_phase`'ten
    senkronlanır, böylece `/devam` aynı yerden sürer.
    """

    def __init__(self, *, project_idea: str) -> None:
        self.project_idea = (project_idea or "").strip()
        self._phase_index = 0
        self._phase_turns: dict[str, int] = {}
        self._completed: set[str] = set()
        self._last_evidence = ""

    # ------------------------------------------------------------- yardımcılar
    @property
    def phase(self) -> PhaseSpec:
        return PHASES[min(self._phase_index, len(PHASES) - 1)]

    @property
    def phase_key(self) -> str:
        return self.phase.key

    def sync(self, *, current_phase: str | None) -> None:
        """Koşu durumundaki aşamayı (özellikle `/devam` sonrası) devralır."""
        key = (current_phase or "").strip()
        if key in PHASE_ORDER:
            index = PHASE_ORDER.index(key)
            if index > self._phase_index:
                self._phase_index = index
            self._completed.update(PHASE_ORDER[: self._phase_index])

    def _advance(self) -> None:
        self._completed.add(self.phase_key)
        self._phase_index = min(self._phase_index + 1, len(PHASES) - 1)

    def memory(self) -> str:
        """İşaretli kontrol listesi (durum dosyasında `memory_summary` olur)."""
        lines = [f"Proje: {_shorten(self.project_idea, 160)}", "Aşama defteri:"]
        for spec in PHASES:
            if spec.key in self._completed:
                mark, tail = "x", "tamamlandı"
            elif spec.key == self.phase_key:
                mark, tail = " ", f"sürüyor ({self._phase_turns.get(spec.key, 0)} tur)"
            else:
                mark, tail = " ", "bekliyor"
            lines.append(f"- [{mark}] {spec.emoji} {spec.title} — {tail}")
        if self._last_evidence:
            lines.append(f"Son kanıt: {self._last_evidence}")
        return "\n".join(lines)

    def _instruction(
        self,
        spec: PhaseSpec,
        *,
        turn: int,
        max_turns: int,
        note: str = "",
        blocker: bool = False,
        turns_used: int = 0,
    ) -> str:
        """Agent'a giden tek turluk talimat (ask_user yasak, kanıt zorunlu)."""
        steps = "\n".join(
            f"{index}. {item}" for index, item in enumerate(spec.objectives, start=1)
        )
        parts = [
            f"🎯 AŞAMA {self._phase_index + 1}/{len(PHASES)} — {spec.emoji} {spec.title}",
            f"Proje: {_shorten(self.project_idea, 400)}",
            f"Bu turun hedefi: {spec.goal}",
            f"Tur: {turn}/{max_turns} · bu aşamada geçen tur: {turns_used}",
            "",
            "Yapılacaklar:",
            steps,
            "",
            _WORK_PACKAGE_HINT,
            "",
            _EVIDENCE_HINT,
        ]
        if blocker:
            parts.append(
                "⚠️ ETKİLEŞİM ENGELİ: ask_user yasak — onay penceresi/soru sorma. "
                "Kendi kararını ver, varsayılanı uygula ve işi yürütmeye devam et."
            )
        if note:
            parts.append(f"Not: {note}")
        parts.append(
            "Bitirirken 3 satır yaz: (1) ne yaptım, (2) hangi kanıtı ürettim, (3) ne kaldı."
        )
        return "\n".join(parts)

    # ---------------------------------------------------------------- kararlar
    def kickoff(
        self,
        *,
        max_turns: int,
        planned_turns: int = 0,
        deadline_note: str = "",
    ) -> MaxDecision:
        """İlk karar: aşama 1 talimatı + akşam planı + hafıza defteri."""
        planned = planned_turns or min(max(6, max_turns // 2 or 6), max_turns)
        plan = "\n".join(
            f"{index}. {spec.emoji} {spec.title} — {spec.goal}"
            for index, spec in enumerate(PHASES, start=1)
        )
        return MaxDecision(
            status="DEVAM",
            phase=self.phase_key,
            evaluation=(
                "Yerel sistematik motor devrede (Max gerekmez): aşamalar kanıtla "
                "ilerler, basit hatalar koşuyu durdurmaz."
            ),
            updated_memory=self.memory(),
            message_to_agent=self._instruction(
                self.phase,
                turn=1,
                max_turns=max_turns,
                note=deadline_note,
            ),
            raw_response="local-engine:kickoff",
            planned_turns=planned,
            evening_plan=plan,
            active_goal=self.phase.goal,
            idea_ledger=plan,
        )

    def next_step(
        self,
        *,
        completed_turns: int,
        max_turns: int,
        planned_turns: int,
        current_phase: str | None = None,
        agent_reply_text: str = "",
        sandbox_evidence: str = "",
        has_blocker: bool = False,
        anti_loop_warning: str = "",
    ) -> MaxDecision:
        """Tur bittiğinde sıradaki talimatı üretir (aşama geçişi veya derinleştirme)."""
        self.sync(current_phase=current_phase)
        spec = self.phase
        self._phase_turns[spec.key] = self._phase_turns.get(spec.key, 0) + 1
        used = self._phase_turns[spec.key]

        evidence_blob = f"{agent_reply_text}\n{sandbox_evidence}"
        met = _contains_any(evidence_blob, spec.evidence_keys)
        self._last_evidence = _shorten(
            " ".join(sandbox_evidence.split()) or "kanıt metni yok", 220
        )
        # Aşama bütçesi: planın aşama başına payı (+1 güvenlik turu).
        share = max(
            spec.min_turns,
            int(max(1, planned_turns or max_turns) / len(PHASES)) + 1,
        )

        # İki çıkış yolu vardır: kanıt görüldü **ya da** aşama sert bütçesini
        # doldurdu. İkincisi olmadan tek bir aşama tüm turları yiyebilir ve koşu
        # "tur sınırı"nda durur — kullanıcı sözleşmesine aykırı.
        hard_budget = share + 2
        if (met and used >= spec.min_turns) or used >= hard_budget:
            return self._complete_phase(
                spec,
                completed_turns=completed_turns,
                max_turns=max_turns,
                planned_turns=planned_turns,
                has_blocker=has_blocker,
                partial=not met,
            )

        note = ""
        if anti_loop_warning:
            note = anti_loop_warning
        elif used >= share + 1:
            note = (
                "Bu aşama beklenenden uzun sürdü. Görevi KÜÇÜLT: tek bir eksik/hatayı seç, "
                "küçük ve geri alınabilir bir değişiklikle çöz; büyük refactor yapma."
            )
        elif not met:
            note = (
                "Bu aşamanın kanıtı henüz görünmedi. Önce en küçük çalışan parçayı "
                "çalıştırıp çıktısını göster; sonra bir sonraki maddeye geç."
            )

        return MaxDecision(
            status="DEVAM",
            phase=spec.key,
            evaluation=(
                f"{spec.emoji} {spec.title}: {used}. tur. "
                + ("Kanıt görüldü, aşama tamamlanıyor." if met else "Kanıt bekleniyor.")
            ),
            updated_memory=self.memory(),
            message_to_agent=self._instruction(
                spec,
                turn=completed_turns + 1,
                max_turns=max_turns,
                note=note,
                blocker=has_blocker,
                turns_used=used,
            ),
            raw_response=f"local-engine:{spec.key}:{used}",
            active_goal=spec.goal,
        )

    def _complete_phase(
        self,
        spec: PhaseSpec,
        *,
        completed_turns: int,
        max_turns: int,
        planned_turns: int,
        has_blocker: bool,
        partial: bool = False,
    ) -> MaxDecision:
        """Aşamayı kapatır: sonraki aşamaya geçiş ya da (son aşamada) bitiş.

        ``partial=True`` kanıt görülmeden sert bütçeyle geçildiğini bildirir;
        hafıza defterine "kısmi" olarak yazılır ki teslim raporu dürüst kalsın.
        """
        finished_all = spec.key == PHASES[-1].key
        next_spec = PHASES[min(self._phase_index + 1, len(PHASES) - 1)]
        if partial:
            self._last_evidence = (
                f"{spec.title}: kanıt sınırlı, aşama sert bütçeyle kısmi geçildi"
            )
        self._advance()

        if finished_all:
            if completed_turns >= max(1, min(planned_turns or max_turns, max_turns)):
                return MaxDecision(
                    status="TAMAMLANDI",
                    phase=spec.key,
                    evaluation=(
                        f"🏁 {spec.emoji} {spec.title} tamamlandı; teslim raporu ve "
                        f"kanıtlar üretildi ({completed_turns} tur)."
                    ),
                    updated_memory=self.memory(),
                    message_to_agent="",
                    raw_response=f"local-engine:done:{completed_turns}",
                )
            return self._repeat_phase_decision(
                spec,
                completed_turns=completed_turns,
                max_turns=max_turns,
                has_blocker=has_blocker,
                note=(
                    "Rapor hazır. Tur bütçesi dolmadığı için son bir sağlamlaştırma turu: "
                    "en riskli akışı yeniden çalıştır, çıktısını göster ve raporu güncelle."
                ),
            )

        return MaxDecision(
            status="HEDEF_TAMAM",
            # Ajan artık **sonraki** aşamada çalışacak: durum kartı geride kalmasın.
            phase=next_spec.key,
            evaluation=(
                (f"◐ {spec.emoji} {spec.title} kısmi tamamlandı. " if partial
                 else f"✅ {spec.emoji} {spec.title} tamamlandı. ")
                + f"Sonraki hedef: {next_spec.emoji} {next_spec.title}."
            ),
            updated_memory=self.memory(),
            message_to_agent=self._instruction(
                next_spec,
                turn=completed_turns + 1,
                max_turns=max_turns,
                blocker=has_blocker,
                turns_used=0,
            ),
            raw_response=f"local-engine:phase-done:{spec.key}",
            active_goal=next_spec.goal,
            next_goal=next_spec.goal,
            learnings=f"{spec.title} tamamlandı; kanıt: {_shorten(self._last_evidence, 160)}",
        )

    def _repeat_phase_decision(
        self,
        spec: PhaseSpec,
        *,
        completed_turns: int,
        max_turns: int,
        has_blocker: bool,
        note: str,
    ) -> MaxDecision:
        return MaxDecision(
            status="DEVAM",
            phase=spec.key,
            evaluation=note,
            updated_memory=self.memory(),
            message_to_agent=self._instruction(
                spec,
                turn=completed_turns + 1,
                max_turns=max_turns,
                note=note,
                blocker=has_blocker,
                turns_used=self._phase_turns.get(spec.key, 0),
            ),
            raw_response=f"local-engine:hardening:{spec.key}",
            active_goal=spec.goal,
        )


class LocalMaxBridge(MaxBridge):
    """Yerel modda `max_bridge` alanını dolduran **pasif** köprü.

    Karar motoru kaldırıldığında orkestratörün köprüye hiç ihtiyacı yoktur; bu
    sınıf yalnız arayüzü karşılar. `complete()` çağrılırsa bu bir programlama
    hatasıdır (yerel motor devredeyken Max'a gidilmez) ve sessizce yutulmaz.
    """

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        raise MaxBridgeError(
            "Yerel karar modunda Max çağrılmaz; koşu yerel motorla yürür."
        )


#: Yerel motorun "kanıt" saydığı anahtar kelimeler — testler ve doküman için.
EVIDENCE_WORDS: tuple[str, ...] = tuple(
    sorted({key for spec in PHASES for key in spec.evidence_keys})
)

_WHITESPACE_RE = re.compile(r"\s+")


def compact(text: str, limit: int = 160) -> str:
    """Tek satırlık özet (Telegram ve loglar için)."""
    return _shorten(_WHITESPACE_RE.sub(" ", text or ""), limit)


__all__ = [
    "EVIDENCE_WORDS",
    "LocalDecisionEngine",
    "LocalMaxBridge",
    "PHASES",
    "PHASE_ORDER",
    "PhaseSpec",
    "compact",
]
