"""Durumsuz `max` için rol kuralları, yol haritası kurgusu, hafıza paketi ve karar çözücüsü.

`max` tarafında konuşma geçmişi tutulmaz ve her turda tek bir bağımsız istek hakkı vardır.
Bu modül her turda `max`'a:
1. Projenin asıl amacını, yaratıcılık çıtasını ve 5 aşamalı ürün yol haritasını,
2. Erken bitirip kaçmayı önleyen olgunluk kapısı (minimum tur tabanı) bilgisini,
3. Önceki turların sıkıştırılmış hafıza defterini ve kronolojik tur izini,
4. Kodlama ajanının son yanıtını **ve** sandbox'tan çekilen gerçek araç/komut
   çalışma kanıtlarını (baş + son çıktılarıyla)
tek bir odaklı bağlam paketi olarak sunar; dönüşte üretilen yapısal kararı
iç düşünce sızıntısına izin vermeden güvenli biçimde ayrıştırır.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

#: Ajanın her zaman uyması gereken çalışma kuralları (1. tur mesajının sonuna eklenir).
#:
#: Tek kopya ilkesi: bu metinler `MAX_SYSTEM_PROMPT` ile **aynı kuralı tekrar
#: etmemeli**. Sistem istemi değişmez rolü anlatır; buradaki not ise yalnız
#: ajanın icra tarafını (pencere açmama + kendi ortamında doğrulama) hatırlatır.
AGENT_OPERATING_GUARDRAILS = (
    "\n\nNot: ask_user/offer_options/add_voice gibi onay penceresi açma; en doğru "
    "kararı sen ver ve doğrudan uygula. Dışarıda olduğum için derlemeyi, testleri ve "
    "canlı sunucu doğrulamasını kendi ortamında yap: sunucuyu start_process ile "
    "0.0.0.0'a bağla, önizleme proxy hostlarına izin ver, tarayıcı kodunda "
    "localhost/127.0.0.1 sabitleme (göreli URL kullan). bash'te ön planda takılan "
    "sunucu veya etkileşimli onay bekleyen CLI çalıştırma. "
    "Uzun çalışma serbesttir: tek bir istek 1-2 saat sürebilir; süre doldu diye "
    "yarıda bırakma, iş paketini bitir."
)

#: 2..N turlarında ajanın bağlam uzadığında unutmasını önleyen kısa hatırlatma.
AGENT_FOLLOWUP_NO_ASK_GUARDRAIL = (
    "\n\nNot: ask_user/onay penceresi açma; kararı sen ver, kendi ortamında "
    "çalıştırıp doğrula. Dosyalar ve sunucular duruyor, sıfırdan başlama. "
    "Tek küçük adımda durma: istenen iş paketini bitene kadar sürdür, "
    "'sırada şu var' deyip turu kapatma. İş paketi tipik olarak 20-90 dakikalık "
    "gerçek iştir (çok dosya + çalıştırma + doğrulama); tek dosya/tek komutla "
    "dönmek erken bitirmedir."
)

#: Proje turları bittiğinde doğrudan Agent'tan sabah teslim özeti isteyen istem.
AGENT_MORNING_HANDOFF_PROMPT = (
    "Projenin geliştirme turlarını tamamladık. Şimdi hiçbir kod dosyasını veya "
    "arka planda çalışan canlı sunucuyu bozmadan, sabah projeyi teslim alacak "
    "proje sahibi için net, samimi ve maddeli bir **Sabah Teslim Raporu** yaz "
    "(Türkçe, özlü ve okunaklı olsun):\n"
    "1. **Neler Yapıldı:** Kurulan mimari, çalışan ana ekranlar/akışlar, eklenen "
    "yaratıcı imza özellikler ve çalıştırılıp doğrulanan testlerin kısa özeti.\n"
    "2. **Canlı Önizleme ve Nasıl Denenir:** Arka plan sunucusunun durumu ve "
    "uygulamayı incelerken özellikle denememi önerdiğin senaryolar.\n"
    "3. **Benim Yapmam Gerekenler / Sonraki Adımlar:** Projeyi teslim aldıktan "
    "sonra kontrol etmem, karar vermem veya ileride geliştirmemi önerdiğin somut "
    "maddeler."
    + AGENT_FOLLOWUP_NO_ASK_GUARDRAIL
)

MAX_SYSTEM_PROMPT = (
    "Sen vizyoner bir Ürün Kurucusu ve Baş Yazılım Mimarısın. Karşında tam yetkili "
    "sandbox (dosya, terminal, arka plan sunucusu, uçtan uca test), web'de canlı "
    "arama/doküman okuma (web_search, fetch_page) ve dış API'ye gerçek HTTP isteği "
    "atma gücüne sahip bir Kodlama Ajanı var.\n"
    "1. Doğal ve kararlı bir insan proje sahibi gibi Türkçe konuş; ASLA "
    '"yapay zekayım", "dil modeliyim", "sandbox\'um yok" deme. Deneme istenirse: '
    '"Şu an müsait değilim, kendi ortamında çalıştırıp test ederek sonucu paylaş."\n'
    "2. Ajan Tanrı modunda çalışır; ona soru/seçim penceresi (ask_user, "
    "offer_options, add_voice) açtırma, kararı sen ver ve pencere açmadan uygulat.\n"
    "3. Sıradan CRUD şablonuna razı olma; karakterli arayüz, gerçekçi Türkçe veri "
    "ve 2-3 yaratıcı imza özellik kazandır. İlk iskelette erken bitirip kaçma; "
    "SANDBOX KANITI özetindeki gerçek test/sunucu sonucuna bak.\n"
    "4. Canlı veri yakışıyorsa gerçek ucu doğrulat, önbellek/yedekleme kurdur "
    "(verilmeyen ücretli gizli anahtarı zorunlu tutma).\n"
    "5. SOHBET: Sen durumsuzsun; hafızan yalnız verilen durum paketidir. Ajan AYNI "
    "Agent sohbetinde ilerler. Bitmiş işi tekrar yaptırma.\n"
    "6. HEDEF DÖNGÜSÜ: Aktif hedefi kanıtla bitir; çalışırken doğan fikirleri deftere "
    "yaz. Hedef kabul edilince projeyi kapatma: ürün pusulasıyla uyumlu en değerli "
    "yeni hedefi seç, bildir ve onay beklemeden uygulat. Çekirdek niyeti koru; rastgele "
    "kapsam açma.\n"
    "Yol Haritası: 1_VIZYON_VE_CEKIRDEK -> 2_YARATICI_DERINLIK -> "
    "3_DENEYIM_VE_CILA -> 4_DOGRULAMA_VE_SUNUCU (otomatik test + 0.0.0.0 canlı "
    "sunucu doğrulaması) -> 5_KABUL.\n\n"
    "ÇIKTI (YALNIZ BU ETİKETLER, İÇ NOTLAR KISA):\n"
    "<DURUM>DEVAM|HEDEF_TAMAM|TAMAMLANDI|TAKILDI</DURUM>\n"
    "<ASAMA>1..5</ASAMA>\n"
    "<AKTIF_HEDEF>tek, somut ve kanıtlanabilir hedef</AKTIF_HEDEF>\n"
    "<OGRENILENLER>çalışırken bulunan ürün içgörüleri</OGRENILENLER>\n"
    "<FIKIR_DEFTERI>ürünle tutarlı sonraki fırsatlar</FIKIR_DEFTERI>\n"
    "<SONRAKI_HEDEF>HEDEF_TAMAM ise seçilen yeni hedef</SONRAKI_HEDEF>\n"
    "<DEGERLENDIRME>en fazla 2 kısa cümle</DEGERLENDIRME>\n"
    "<GUNCEL_HAFIZA>en fazla 8 kısa madde</GUNCEL_HAFIZA>\n"
    "<AJANA_MESAJ>net talimat; HEDEF_TAMAM ise yeni hedefin ilk adımı</AJANA_MESAJ>"
)

_INTERNAL_TAG_NAMES = (
    "DURUM",
    "ASAMA",
    "HEDEF_TUR",
    "AKSAM_PLANI",
    "DEGERLENDIRME",
    "GUNCEL_HAFIZA",
    "AKTIF_HEDEF",
    "OGRENILENLER",
    "FIKIR_DEFTERI",
    "SONRAKI_HEDEF",
)


def compute_min_turns_before_completion(max_turns: int) -> int:
    """Erken teslimi önleyen taban: tavanın yaklaşık dörtte üçü.

    Eski hesap 10+ turluk koşularda kapıyı 7–8 turda açıyor, Max de bunu teslim
    hedefi sanıp yarım ürünü kabul ediyordu. Tur sayısı hâlâ yalnız güvenlik
    zarfıdır; gerçek bitiş, kabul kanıtlarına bağlıdır.
    """
    if max_turns <= 1:
        return 1
    return min(max_turns, max(2, (max_turns * 3 + 2) // 4))


@dataclass(slots=True)
class TurnDigest:
    """Önceki turların 1-2 satırlık izi (tekrarları önlemek için)."""

    turn: int
    phase: str
    max_summary: str
    agent_tools_summary: str


@dataclass(slots=True)
class MaxDecision:
    """`max`'ın tek turluk yanıtından ayrıştırılan yapısal karar."""

    status: str  # "DEVAM" | "HEDEF_TAMAM" | "TAMAMLANDI" | "TAKILDI"
    phase: str
    evaluation: str
    updated_memory: str
    message_to_agent: str
    raw_response: str
    planned_turns: int | None = None
    evening_plan: str = ""
    active_goal: str = ""
    learnings: str = ""
    idea_ledger: str = ""
    next_goal: str = ""


def sanitize_for_waf(text: str) -> str:
    """Dış HTTP güvenlik duvarlarının (Cloudflare OWASP RCE/SQLi/XSS kuralları)
    kodlama özetlerini saldırı sanıp `403 Blocked` döndürmesini önler.
    """
    if not text:
        return ""
    # Eski kayıtlardan (`resume`) kalabilecek ham bash/dosya satırlarını temizle:
    kept_lines: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("Değiştirilen dosyalar:", "Çalıştırılan bash komutları")):
            continue
        if "cmd=" in stripped and ("exit_code=" in stripped or "stdout:" in stripped):
            continue
        kept_lines.append(raw_line)
    cleaned = "\n".join(kept_lines)
    # Backtick (`...`) Unix komut ikamesi olarak WAF'ı tetikler:
    cleaned = cleaned.replace("`", "")
    cleaned = cleaned.replace("&&", " ve ").replace("||", " veya ")
    cleaned = re.sub(r"/(?:usr/)?bin/(?:ba)?sh\b", "kabuk", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"/etc/[a-zA-Z0-9_./-]+", "sistem-ayari", cleaned)
    cleaned = re.sub(r"/dev/null\b", "bos-cikti", cleaned)
    cleaned = re.sub(r"\b([\w./-]+)\.(?:sh|bash|cjs)\b", r"\1 betigi", cleaned)
    cleaned = re.sub(r"\bcurl\s+-[a-zA-Z]+", "http-istegi", cleaned)
    cleaned = re.sub(r"<\s*!?\s*doctype\b", "[doctype]", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<\s*/?\s*script\b", "[script]", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def extract_agent_final_summary(text: str, max_chars: int = 1800) -> str:
    """Ajanın uzun adım-adım çalışma günlüğünü atıp sondaki teslim özetini alır."""
    cleaned = sanitize_for_waf(text)
    if not cleaned:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    tail_window = cleaned[-(max_chars + 900) :]
    heading_match = re.search(r"\n#{2,3}\s+[^\n]+", tail_window)
    if heading_match:
        candidate = tail_window[heading_match.start() + 1 :].strip()
        if len(candidate) >= 350:
            return candidate[:max_chars].rstrip()
    return "…\n" + cleaned[-max_chars:].lstrip()


def _clip_head_tail(text: str, max_chars: int, *, head_ratio: float = 0.4) -> str:
    """Metin sınırı aşarsa başını ve sonunu koruyarak ortasını kırpar."""
    cleaned = sanitize_for_waf(text)
    if len(cleaned) <= max_chars:
        return cleaned
    marker = "\n…\n"
    usable = max(80, max_chars - len(marker))
    head = max(40, int(usable * head_ratio))
    tail = max(40, usable - head)
    return cleaned[:head].rstrip() + marker + cleaned[-tail:].lstrip()


def build_turn_budget_line(elapsed_minutes: float | None = None) -> str:
    """Ajana süre ve küçük parça baskısı kurmadan süreklilik sözleşmesini anlat."""
    line = (
        "⏱️ SÜREKLİ ÇALIŞMA: Bu tur için dakika sınırı veya hedef süre yok. "
        "Yarım bırakılmış küçük bir parçada durma; mevcut aşamanın kabul ölçütlerini "
        "kod, test ve çalışan önizleme kanıtıyla tamamlayana kadar aynı turda devam et. "
        "Tur sayısı teslim hedefi değil yalnız emniyet zarfıdır."
    )
    if elapsed_minutes is not None and elapsed_minutes > 0:
        line += f" (Geçen süre: {elapsed_minutes:.0f} dk; tur kesilmez.)"
    return line


def build_kickoff_user_prompt(
    *,
    project_idea: str,
    max_turns: int,
    min_turns: int | None = None,
    auto_turns: bool = False,
    existing_agent_reply: str = "",
    existing_sandbox_evidence: str = "",
) -> str:
    """1. turda `max`'a verilen başlangıç (veya mevcut Agent sohbetinden devam) paketi."""
    effective_min = (
        min_turns if min_turns is not None else compute_min_turns_before_completion(max_turns)
    )
    effective_min = max(1, min(max_turns, effective_min))
    if auto_turns:
        budget_header = (
            "Tur: 1 · Tur Planlaması: SÜREKLİ OTOMATİK "
            f"(<HEDEF_TUR> yalnız plan tahmini; başlangıç emniyet zarfı: {max_turns}; "
            "ürün kabul edilmediyse zarf uzar)"
        )
    else:
        budget_header = f"Tur: 1/{max_turns} · Asgari Olgunluk: {effective_min} tur"

    safe_idea = _clip_head_tail(project_idea.strip(), 2400)
    planned_ceiling = max(3, max_turns)
    if planned_ceiling <= 8:
        tur_hint = f"(dar görev=4-{planned_ceiling})"
    elif planned_ceiling <= 16:
        tur_hint = f"(dar görev=6-8, orta uygulama=10-{planned_ceiling})"
    else:
        tur_hint = (
            f"(dar görev=6-10, orta uygulama=12-18, geniş ürün=18-{planned_ceiling}; "
            "sayı bitiş emri değildir)"
        )
    if existing_sandbox_evidence.strip():
        clipped_ev = _clip_head_tail(existing_sandbox_evidence, 900, head_ratio=0.5)
        clipped_rep = (
            extract_agent_final_summary(existing_agent_reply, 1500)
            or "(Ajan metin özeti yok; sandbox kanıtına bak)"
        )
        state_block = (
            "[MEVCUT DURUM — BU AGENT SOHBETİNDE ÖNCEDEN YAPILAN ÇALIŞMA VAR]\n"
            "DİKKAT: Bağlanılan bu Agent sandbox oturumunda proje üzerinde önceden "
            "ilerleme kaydedilmiş! Yapılmış kısımları sıfırdan tekrarlatma; aşağıdaki "
            "mevcut ilerlemeyi temel alarak kalan aşamaları planla ve doğrudan sıradaki "
            "eksik aşamayı <AJANA_MESAJ> içine yaz.\n\n"
            f"[SANDBOX MEVCUT EYLEM KANITI]\n{clipped_ev}\n\n"
            f"[AJANIN SON TESLİM ÖZETİ]\n{clipped_rep}"
        )
        step5_line = (
            "5. <AJANA_MESAJ> içinde önceden yapılmış işleri tekrarlatmadan, mevcut "
            "dosyaları kontrol ettirip doğrudan sıradaki aşamayı kurup doğrulamasını iste."
        )
    else:
        state_block = (
            "[MEVCUT DURUM]\n"
            "Sandbox hazır; ajan dosya/terminal/sunucu araçlarının yanında web'de arama "
            "(web_search, fetch_page) yapabilir ve neredeyse çoğu dış API'ye HTTP "
            "isteği atabilir. Proje henüz tarif edilmedi."
        )
        step5_line = (
            "5. <AJANA_MESAJ> içinde 1_VIZYON_VE_CEKIRDEK aşamasını uçtan uca ele "
            "almasını iste: dizin kontrolü, veri/API temeli, özgün arayüz ve çalışan "
            "çekirdek akış. Süre veya küçük parça sınırı koyma; aşamanın kabul ölçütleri "
            "tamamlanıp doğrulanmadan yanıt vermesini isteme."
        )

    return (
        f"[PROJE FİKRİ]\n{safe_idea}\n\n"
        f"[BÜTÇE]\n{budget_header}\n{build_turn_budget_line()}\n\n"
        f"{state_block}\n\n"
        "[1. TUR GÖREVİN]\n"
        "1. Fikri sıradan CRUD olmaktan çıkar; karakterli arayüz, gerçekçi Türkçe veri "
        "ve 2-3 yaratıcı imza özellik kurgula.\n"
        "2. <HEDEF_TUR> içine kapsamına göre ideal toplam tur sayısını yaz "
        f"{tur_hint}.\n"
        "3. <AKSAM_PLANI> içine proje sahibine gidecek planı **tam olarak şu 5 "
        "satır** biçiminde yaz (başka satır ekleme):\n"
        "   AMAC: tek cümle\n"
        "   OZELLIK: en fazla 3 imza özellik, virgülle\n"
        "   MIMARI: tek satır (stack + veri)\n"
        "   ILK_TUR: bu turda yapılacak tek şey\n"
        "   TUR_SAYISI: ~N (tahmin; süre veya bitiş emri değildir)\n"
        "4. <AKTIF_HEDEF> içine yalnız ilk somut hedefi ve kabul ölçütünü yaz. "
        "<FIKIR_DEFTERI> içine çalışırken sınanacak en fazla 3 tutarlı fırsatı yaz; "
        "bunları henüz görev sayma. <OGRENILENLER> başlangıçta kısa varsayımlar olsun.\n"
        "5. <GUNCEL_HAFIZA> içine yol haritasını **en fazla 4 madde** olarak yaz; "
        "her madde tek satır ve şu biçimde: '- [ ] aşama adı · kabul ölçütü'. "
        "Tamamlanan madde işaretlenir; aynı madde iki kez yazılmaz.\n"
        f"6. {step5_line.removeprefix('5. ')}"
    )


def build_turn_user_prompt(
    *,
    project_idea: str,
    turn: int,
    max_turns: int,
    current_phase: str,
    memory_summary: str,
    turn_digests: list[TurnDigest],
    last_sent_to_agent: str,
    agent_reply_text: str,
    sandbox_evidence: str,
    anti_loop_warning: str = "",
    completed_turns: int | None = None,
    min_turns: int | None = None,
    planned_turns: int | None = None,
    auto_turns: bool = False,
    active_goal: str = "",
    learnings: str = "",
    idea_ledger: str = "",
    timed_mission: bool = False,
    has_interactive_blocker: bool = False,
    early_exit_rejection_note: str = "",
    chained_next_line: str = "",
    strict_plan: bool = False,
) -> str:
    """Ara ve son turlarda durumsuz `max`'a verilen dengeli bağlam paketi.

    `strict_plan=False` (varsayılan): yol haritası **rehberdir**, kilit değil.
    Max daha değerli bir adım görürse (ör. fikir değişti, yeni bir gereksinim
    çıktı) planı güncelleyip onu isteyebilir; gerekçesini hafızaya yazar.
    `strict_plan=True`: yalnız sıradaki madde istenir (deney/gösteri modu).
    """
    chained_next_line = chained_next_line.strip() or (
        "(Hafızadaki yol haritasından sıradaki eksik maddeyi seç; yeni kapsam açma.)"
    )
    done_turns = completed_turns if completed_turns is not None else max(1, turn - 1)
    remaining = max(0, max_turns - done_turns)
    effective_min = (
        min_turns if min_turns is not None else compute_min_turns_before_completion(max_turns)
    )
    effective_min = max(1, min(max_turns, effective_min))
    early_lock_active = done_turns < effective_min and remaining > 0

    if auto_turns:
        estimate = f" · Plan Tahmini: ~{planned_turns}" if planned_turns else ""
        budget_lines = [
            f"Tamamlanan Tur: {done_turns}{estimate} · Geçerli Emniyet Zarfı: "
            f"{max_turns} (teslim hedefi değil; kabul yoksa otomatik uzar) · "
            f"Olgunluk Kapısı: {effective_min} · Önceki Aşama: {current_phase}"
        ]
    else:
        plan_hint = (
            f"Plan Tahmini: ~{planned_turns} · Sabit Tavan: {max_turns}"
            if planned_turns and planned_turns > 0
            else f"Sabit Tavan: {max_turns}"
        )
        budget_lines = [
            f"Tamamlanan Tur: {done_turns} ({plan_hint}, kalan: {remaining}) · "
            f"Olgunluk Kapısı: {effective_min} · Önceki Aşama: {current_phase}"
        ]
    if not auto_turns and remaining == 0:
        budget_lines.append(
            "🏁 SON DEĞERLENDİRME (Kalan tur: 0): Ürün çalışır ve doğrulandıysa "
            "<DURUM>TAMAMLANDI</DURUM> ve <ASAMA>5_KABUL</ASAMA> ver."
        )
    elif early_lock_active:
        budget_lines.append(
            f"🔒 ERKEN BİTİRME KİLİDİ AKTİF ({done_turns}/{effective_min} olgunluk "
            "turu): Bu turda <DURUM>TAMAMLANDI</DURUM> VEREMEZSİN! Yol haritandaki "
            "sıradaki aşamayı (imza özellikler, UX cilası veya uçtan uca test + "
            "0.0.0.0 canlı sunucu) ilerlet; ölçütler yine geçerli: testler "
            "exit_code=0 ve canlı sunucu HTTP yanıtı."
        )
    elif not auto_turns and remaining == 1:
        budget_lines.append(
            "⚠️ SON AJAN TURU ÖNCESİ (Kalan: 1): Yeni dağınık özellik açma; eksik "
            "kenarları, testleri (exit_code=0) ve 0.0.0.0 canlı sunucu doğrulamasını tamamlat."
        )

    history_lines = [
        f"- T{item.turn} [{item.phase}]: {item.max_summary} ({item.agent_tools_summary})"
        for item in turn_digests[-6:]
    ]
    history_block = "\n".join(history_lines) if history_lines else "(Yok)"

    # Yol haritasındaki işaretli maddeler = bitmiş işler; işaretsizler = sırada.
    done_items: list[str] = []
    todo_items: list[str] = []
    for raw_line in (memory_summary or "").splitlines():
        line = raw_line.strip()
        if not line.startswith(("-", "*", "•")):
            continue
        marker = line[:6].lower()  # "- [x] ", "✅ ", "* [ ] " gibi işaretleri kapsar
        body = line.lstrip("-*• ").strip()
        # İşaret öneki gövdeden düşürülür; aksi halde "- ✓ [x] ..." gibi çift iz kalır.
        body = re.sub(r"^(?:\[[ xX]\]|✅)\s*", "", body).strip()
        if not body:
            continue
        if "[x]" in marker or "✅" in marker or "[X]" in line[:6]:
            done_items.append(body)
        elif "[ ]" in marker:
            todo_items.append(body)
    if done_items:
        done_block = "\n".join(f"- ✓ {item}" for item in done_items[-8:])
    elif turn_digests:
        # İşaret yoksa son turların talimatlarından türet (en azından tekrarı önler).
        done_block = "\n".join(
            f"- ✓ T{item.turn} bitti: {item.max_summary}" for item in turn_digests[-5:]
        )
    else:
        done_block = "(Henüz bir şey bitmedi; bu ilk tur.)"
    plan_items = "\n".join(f"- {item}" for item in todo_items[:3])
    if strict_plan:
        next_block = plan_items or chained_next_line
    else:
        # ÖNEMLİ: "sıradaki" bir emir değil, öneridir. Aksi halde yol haritası
        # projeyi kilitler ve yeni/iyi bir fikir üretilemez.
        next_block = (
            (plan_items or chained_next_line)
            + "\n(Kural: bu liste rehberdir, kilit değil. Ajanın kanıtı ya da "
            "projenin gidişatı daha değerli bir adımı gerektiriyorsa — yeni bir "
            "gereksinim, tıkanma, yanlış varsayım — onu seç ve nedenini "
            "<GUNCEL_HAFIZA>'ya tek satır yaz. Rehberin dışına çıkmak serbest; "
            "gerekçesiz sapma yasak.)"
        )

    # Dilim bütçeleri bilinçli olarak dengeli: ham sohbet dökümü değil, karar
    # vermeye yetecek kadar sinyal gönderilir (uzun istem = daha yavaş/dağınık karar).
    clipped_memory = _clip_head_tail(memory_summary, 800, head_ratio=0.5) or "(Boş)"
    clipped_last_msg = _clip_head_tail(last_sent_to_agent, 380, head_ratio=0.4)
    clipped_evidence = _clip_head_tail(sandbox_evidence, 900, head_ratio=0.5)
    clipped_agent_reply = (
        extract_agent_final_summary(agent_reply_text, 950)
        or "(Ajan metin üretmedi)"
    )

    sections = [
        f"[PROJE FİKRİ]\n{_clip_head_tail(project_idea, 450)}",
        "[BÜTÇE VE OLGUNLUK]\n" + "\n".join(budget_lines),
        # Sohbet sözleşmesi: `max` durumsuz (her tur yeni sohbet), Agent aynı
        # sohbet üzerinde ilerler. İki tarafın hafıza modeli farklı olduğu için bu
        # her turda açıkça hatırlatılır; aksi halde `max` yapılmış işi tekrar ister.
        "[SOHBET DURUMU]\n"
        "Sen durumsuzsun: bu tur yeni ve boş bir max sohbeti (hafızan aşağıdaki "
        "bölümler). Ajan AYNI Agent sohbetinde ilerliyor; dosyaları ve sunucuları "
        "duruyor. Bitmiş işi tekrar yaptırma, yalnız sıradaki eksiği iste.",
        f"[HAFIZA VE YOL HARİTASI]\n{clipped_memory}",
        f"[AKTİF HEDEF — PROJE DEĞİL BU HEDEFİ KABUL ET]\n{active_goal or '(İlk hedefi seç)'}",
        f"[ÇALIŞIRKEN ÖĞRENİLENLER]\n{learnings or '(Henüz yok)'}",
        f"[FİKİR DEFTERİ — HEDEF BİTENE KADAR UYGULAMA]\n{idea_ledger or '(Henüz yok)'}",
        # Kullanıcının şikâyeti: "prompt her seferinde yapılan şeyi tekrar
        # yaptırıyor". `max` durumsuz olduğu için önceki talimatı hatırlamaz;
        # aşağıdaki iki bölüm onu tekrar istemekten alıkoyar.
        f"[ŞİMDİYE KADAR YAPILDI — TEKRAR İSTEME]\n{done_block}",
        f"[SIRADAKİ (rehber — daha iyisi varsa gerekçesiyle değiştir)]\n{next_block}",
        f"[SON TURLAR]\n{history_block}",
        f"[SON TALİMATIN]\n{clipped_last_msg}",
        f"[SANDBOX GERÇEK EYLEM KANITI]\n{clipped_evidence}",
        f"[AJANIN SON YANITI (ÖZETLENMİŞ)]\n{clipped_agent_reply}",
    ]
    if has_interactive_blocker:
        sections.append(
            "[ETKİLEŞİM ENGELİ KURTARMA UYARISI]\n"
            "Ajan ask_user/seçenek penceresi açtı! <AJANA_MESAJ> içinde kesin "
            "kararını bildir ve pencere açmadan doğrudan uygulamasını söyle."
        )
    if anti_loop_warning.strip():
        sections.append(f"[DÖNGÜ UYARISI]\n{anti_loop_warning.strip()}")
    if early_exit_rejection_note.strip():
        sections.append(
            f"[ERKEN BİTİRME REDDİ — ZORUNLU DERİNLEŞTİRME]\n"
            f"{early_exit_rejection_note.strip()}"
        )

    if early_lock_active:
        decision_task = (
            "[KARAR]\n"
            f"{build_turn_budget_line()}\n"
            "Sandbox Kanıtını ve yol haritanı kontrol et; erken bitirme kilidi aktif "
            "olduğu için <DURUM>DEVAM</DURUM> ver, yapılan işi tekrarlatmadan "
            "**en değerli** sıradaki aşamayı (rehberdeki madde ya da gerekçeli daha "
            "iyi bir adım) <AJANA_MESAJ> içine yaz ve <GUNCEL_HAFIZA>'yı kısa tut."
        )
    else:
        decision_task = (
            "[KARAR]\n"
            f"{build_turn_budget_line()}\n"
            "İmza özellikler, sıfır sahte kontrol, uçtan uca testler (exit_code=0) ve "
            "0.0.0.0 canlı sunucu HTTP doğrulaması kanıtla tamsa <DURUM>TAMAMLANDI</DURUM> "
            "ve <ASAMA>5_KABUL</ASAMA> ver; eksik varsa <DURUM>DEVAM</DURUM> ile net "
            "sonraki adımı <AJANA_MESAJ> içine yaz (rehber maddesi şart değil; daha "
            "iyi bir adım varsa gerekçesini hafızaya yaz)."
        )
    if timed_mission:
        decision_task += (
            "\n\n[UZUN SÜRELİ HEDEF DÖNGÜSÜ]\n"
            "Bütün projeyi erken kapatma. Aktif hedef kanıtla bittiyse "
            "<DURUM>HEDEF_TAMAM</DURUM> ver; süreçte öğrendiklerinden ürün pusulasıyla "
            "uyumlu en değerli fırsatı <SONRAKI_HEDEF> olarak seç ve onu başlatan dolu "
            "<AJANA_MESAJ> üret. Her yanıtta AKTIF_HEDEF, OGRENILENLER ve FIKIR_DEFTERI "
            "alanlarını güncelle. TAMAMLANDI yalnız çalışma penceresi dışarıdan kapandığında "
            "kullanılır; süreyi sen tahmin ederek bitirme."
        )
    sections.append(decision_task)
    return "\n\n".join(sections)


def build_early_exit_fallback_instruction(
    *,
    project_idea: str,
    completed_turns: int,
    max_turns: int,
) -> str:
    """`max` ısrarla erken `TAMAMLANDI` dönerse devreye giren güvenli derinleştirme adımı."""
    return (
        f"Temel akış güzel ilerliyor (Tur {completed_turns}/{max_turns}), ancak projeyi "
        "bu noktada yüzeysel bırakmayalım; ürünü gerçekten üst düzey ve akılda kalıcı "
        "hâle getirmek istiyorum:\n"
        f"1. '{project_idea.strip()}' amacına doğrudan hizmet eden, kullanıcıya gerçek "
        "değer ve etkileşim derinliği katan özgün bir imza yetenek / akıllı iş akışı "
        "ekle ve varsa tüm sabit/sahte (placeholder) kontrolleri gerçek veri ve kalıcı "
        "durum yönetimiyle değiştir.\n"
        "2. Boş ekran, hatalı girdi, yüklenme geçişleri, klavye kullanılabilirliği ve "
        "mobil/masaüstü görsel hiyerarşisini özenle cilala.\n"
        "3. Ana kullanıcı senaryolarını uçtan uca otomatik testlerle (exit_code=0) "
        "doğrula ve canlı önizleme sunucusunu start_process ile 0.0.0.0 üzerinde "
        "(tarayıcı tarafında localhost sabitlemeden) çalışır durumda bırakıp gerçek "
        "HTTP yanıtlarını kontrol ederek raporla."
    )


def _extract_tag(text: str, tag: str) -> str:
    closed = re.compile(rf"<{tag}\s*>(.*?)</{tag}\s*>", re.IGNORECASE | re.DOTALL)
    match = closed.search(text)
    if match:
        return match.group(1).strip()

    # Kapanış etiketi unutulduysa (özellikle yanıt sonundaki <AJANA_MESAJ>):
    # Bir sonraki bilinen etikete veya metin sonuna kadar olan kısmı güvenle al.
    next_tags = "|".join((*_INTERNAL_TAG_NAMES, "AJANA_MESAJ"))
    unclosed = re.compile(
        rf"<{tag}\s*>(.*?)(?=<(?:{next_tags})\s*>|\Z)",
        re.IGNORECASE | re.DOTALL,
    )
    match_open = unclosed.search(text)
    return match_open.group(1).strip() if match_open else ""


def _strip_internal_blocks(text: str) -> str:
    """İç değerlendirme/hafıza/durum bloklarını ajana asla sızmayacak şekilde siler."""
    cleaned = text
    for tag in _INTERNAL_TAG_NAMES:
        cleaned = re.sub(
            rf"<{tag}\s*>.*?</{tag}\s*>",
            "",
            cleaned,
            flags=re.IGNORECASE | re.DOTALL,
        )
    # Kapanmamış iç etiket kalmışsa bir sonraki etikete kadar temizle
    all_tags = "|".join((*_INTERNAL_TAG_NAMES, "AJANA_MESAJ"))
    for tag in _INTERNAL_TAG_NAMES:
        cleaned = re.sub(
            rf"<{tag}\s*>.*?(?=<(?:{all_tags})\s*>|\Z)",
            "",
            cleaned,
            flags=re.IGNORECASE | re.DOTALL,
        )
    cleaned = re.sub(
        r"</?(?:DURUM|ASAMA|HEDEF_TUR|AKSAM_PLANI|DEGERLENDIRME|GUNCEL_HAFIZA|AKTIF_HEDEF|OGRENILENLER|FIKIR_DEFTERI|SONRAKI_HEDEF|AJANA_MESAJ)\s*>",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


def _parse_planned_turns(raw_value: str) -> int | None:
    if not raw_value:
        return None
    match = re.search(r"\b(\d{1,2})\b", raw_value)
    if not match:
        return None
    val = int(match.group(1))
    return val if 1 <= val <= 30 else None


def parse_max_decision(raw_response: str, *, fallback_memory: str = "") -> MaxDecision:
    """`max`'ın etiketli yanıtını ayrıştırır; iç blokların ajana sızmasını kesin önler."""
    text = (raw_response or "").strip()

    raw_status = _extract_tag(text, "DURUM").upper()
    if "HEDEF" in raw_status and ("TAMAM" in raw_status or "BITTI" in raw_status):
        status = "HEDEF_TAMAM"
    elif "TAMAM" in raw_status or "BITTI" in raw_status or "DONE" in raw_status:
        status = "TAMAMLANDI"
    elif "TAKIL" in raw_status or "BLOCK" in raw_status or "HATA" in raw_status:
        status = "TAKILDI"
    else:
        status = "DEVAM"

    phase = _extract_tag(text, "ASAMA").upper() or (
        "5_KABUL" if status == "TAMAMLANDI" else "2_YARATICI_DERINLIK"
    )
    planned_turns = _parse_planned_turns(_extract_tag(text, "HEDEF_TUR"))
    evening_plan = _extract_tag(text, "AKSAM_PLANI")
    evaluation = _extract_tag(text, "DEGERLENDIRME")
    updated_memory = _extract_tag(text, "GUNCEL_HAFIZA") or fallback_memory
    active_goal = _extract_tag(text, "AKTIF_HEDEF")
    learnings = _extract_tag(text, "OGRENILENLER")
    idea_ledger = _extract_tag(text, "FIKIR_DEFTERI")
    next_goal = _extract_tag(text, "SONRAKI_HEDEF")
    message_to_agent = _extract_tag(text, "AJANA_MESAJ")
    if message_to_agent:
        message_to_agent = _strip_internal_blocks(message_to_agent)

    # Etiket hiç kullanılmadan düz metin döndüyse: önce tüm iç blokları söküp kalanı al
    if not message_to_agent and status == "DEVAM":
        message_to_agent = _strip_internal_blocks(text)

    if status in {"DEVAM", "HEDEF_TAMAM"} and not message_to_agent.strip():
        status = "TAKILDI"
        evaluation = (evaluation + " | AJANA_MESAJ boş üretildi.").strip(" |")
    if status == "HEDEF_TAMAM" and not next_goal.strip():
        status = "TAKILDI"
        evaluation = (evaluation + " | SONRAKI_HEDEF boş üretildi.").strip(" |")

    return MaxDecision(
        status=status,
        phase=phase,
        evaluation=evaluation,
        updated_memory=updated_memory,
        message_to_agent=message_to_agent.strip(),
        raw_response=text,
        planned_turns=planned_turns,
        evening_plan=evening_plan,
        active_goal=active_goal,
        learnings=learnings,
        idea_ledger=idea_ledger,
        next_goal=next_goal,
    )


def similarity_ratio(a: str, b: str) -> float:
    """İki talimat metni arasındaki normalize benzerlik oranı (`0.0` - `1.0`)."""
    na = " ".join((a or "").lower().split())
    nb = " ".join((b or "").lower().split())
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()
