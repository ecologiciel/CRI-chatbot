"""Language preferences and verified French source passages for the public ONSSA chat."""

from __future__ import annotations

import re
import unicodedata


_ARABIC = re.compile(r"[\u0621-\u064a]")
_DARIJA_REQUEST = re.compile(
    r"(?:جاوب(?:ني|ونا)?|جيب(?:ني)?|رد(?: عليا| علي)?|اكتب|كتب|شرح(?:لي| ليا)?|فسر)"
    r"\s+(?:ليا\s+|لي\s+)?ب\s*(?:ال)?دارجة\b"
    r"|\b(?:بالدارجة|باللهجة المغربية)\s*[.!؟?،]*$"
    r"|\b(?:r[eé]ponds?|r[eé]pondez|answer|reply)(?:\s+(?:moi|me))?\s+(?:en|in)\s+"
    r"(?:darija(?: marocaine)?|moroccan arabic)\b",
    re.I,
)
_DARIJA_WORDS = re.compile(
    r"\b(?:اش|علاش|شنو|شحال|واش|فين|فاش|ديال|جوج|خاصني|بغيت|اللي|كيفاش|كيعني|كتعني)\b"
)
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


EID_2024_COMMUNIQUE_URLS = (
    "https://www.onssa.gov.ma/wp-content/uploads/2024/03/CP-indentification-version-francaise.pdf",
    "https://www.onssa.gov.ma/wp-content/uploads/2024/03/CP-indentification-version-arabe.pdf",
)
_EID_INSCRIPTION_IN_VISUAL_ORDER = re.compile(
    r"(?<!\w)(?:ال[اأ]ضحى\s+عيد|ىحض(?:ل[اأ]{2}|[اأ]ل[اأ]?)\s+ديع)(?!\w)"
)


def normalize_eid_inscription(text: str) -> str:
    """Restore the published inscription when PDF extraction used visual order."""
    return _EID_INSCRIPTION_IN_VISUAL_ORDER.sub("عيد الأضحى", text)


def normalize_arabic(query: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFKC", query).translate(_DIGITS)
        if not unicodedata.combining(char) and char != "ـ"
    ).translate(str.maketrans("أإآى", "اااي"))


def response_language(query: str) -> str | None:
    text = normalize_arabic(query)
    if re.search(r"\b(?:بالفصحي|بالعربية الفصحي)\s*[.!؟?،]*$", text):
        return "ar"
    if _DARIJA_REQUEST.search(text) or _DARIJA_WORDS.search(text):
        return "darija"
    return "ar" if _ARABIC.search(text) else None


# Each translation is tied to the entire cited French passage. If a section
# is edited, use the published corpus via retrieval until it is reviewed again.
TRANSLATED_PASSAGES = {
    ("snit", "Signification du sigle"): (
        "Le SNIT est le Système national d’identification et de traçabilité animales. "
        "L’identification permet de suivre les animaux, leurs mouvements et la traçabilité "
        "des produits qui en proviennent. Elle contribue au suivi sanitaire et à la gestion du cheptel.",
        "يرمز SNIT إلى النظام الوطني للتعريف بالحيوانات وتتبعها. يتيح التعريف تتبع الحيوانات "
        "وتنقلاتها والمنتجات المتأتية منها، ويساهم في المراقبة الصحية وتدبير القطيع.",
        "SNIT هو النظام الوطني للتعريف بالحيوانات وتتبعها. كيساعد باش يتتبعو الحيوانات "
        "وتنقلاتهم والمنتجات اللي كاتجي منهم، وكيساهم فالتتبع الصحي وتدبير القطيع.",
    ),
    ("agrements", "Établissements alimentaires"): (
        "L’exploitant dépose la demande auprès du service d’inspection de l’ONSSA compétent "
        "pour la province d’implantation. Le dossier comprend des volets administratif et technique. "
        "Les formulaires distincts sont publiés sur la page des établissements agroalimentaires.",
        "يودع المستغِل الطلب لدى مصلحة التفتيش التابعة لأونسا المختصة في الإقليم الذي توجد فيه المنشأة. "
        "ويتكون الملف من شق إداري وشق تقني.",
        "مول المؤسسة كيدفع الطلب عند مصلحة التفتيش ديال الأونسا اللي مختصة فالإقليم فين كاينة المؤسسة. "
        "الدوسي فيه جوج ديال الأجزاء: واحد إداري وواحد تقني.",
    ),
    ("reglementation", "Portée juridique"): (
        "Les consolidations publiées sur le site ONSSA servent de documentation. "
        "Les textes publiés au Bulletin officiel du Royaume du Maroc font foi.",
        "النص المنشور في الجريدة الرسمية للمملكة المغربية هو الذي يُعتدّ به قانونًا. "
        "النسخ المحيّنة على موقع أونسا تُستخدم للتوثيق.",
        "النص اللي كاين فالجريدة الرسمية ديال المملكة المغربية هو اللي كيتعتمد عليه قانونياً. "
        "النسخة المحيّنة فموقع الأونسا كاتستعمل للتوثيق.",
    ),
    ("avis-paiement", "Premier dossier d’acompte"): (
        "L’avis demande une autorisation de virement d’acompte signée avec le formulaire de l’annexe 1, "
        "une copie de l’identifiant commun de l’entreprise (ICE) et une copie du registre du commerce.",
        "يُطلب نموذج تفويض بتحويل التسبيق موقّع (الملحق 1)، ونسخة من المعرّف المشترك للمقاولة (ICE)، "
        "ونسخة من السجل التجاري.",
        "خاصّك ترخيص موقّع بتحويل التسبيق بالنموذج ديال الملحق 1، ونسخة من المعرّف المشترك "
        "ديال المقاولة (ICE)، ونسخة من السجل التجاري.",
    ),
}


def public_topic(query: str) -> tuple[str, str] | None:
    text = normalize_arabic(query)
    if re.search(r"\b(?:19|20)\d{2}\b", text):
        return None
    if re.search(r"\bsnit\b", text, re.I) and re.search(
        r"اختصار|معن|ما هو|اش كي|دور|تتبع|تعريف", text
    ):
        return "snit", "Signification du sigle"
    if all(re.search(pattern, text) for pattern in (
        r"ترخيص|اعتماد", r"صحي", r"غذائي|غداي|اغذيه", r"ملف|دوسي|يودع|فين|اين",
    )):
        return "agrements", "Établissements alimentaires"
    if all(re.search(pattern, text) for pattern in (
        r"نص|نسخه|نسخة", r"قانون|الجريدة الرسمية|قوة قانونية", r"محي|نسخه|نسخة|موقع",
    )):
        return "reglementation", "Portée juridique"
    if all(re.search(pattern, text) for pattern in (
        r"تسبيق|دفعه مسبقه|دفعة مقدمة", r"دفع|اداء|خلاص", r"وثائق|وراق|ملف|اول",
    )):
        return "avis-paiement", "Premier dossier d’acompte"
    return None


def report_question(query: str) -> tuple[str, int | None] | None:
    text = normalize_arabic(query)
    if set(re.findall(r"\b(?:19|20)\d{2}\b", text)) != {"2018"} or "استيراد" not in text:
        return None

    rejected = re.search(r"رفض|مرفوض|مرتجع|مرجوع", text)
    lots = re.search(r"شحن(?:ة|ات)|ارسالي(?:ة|ات)|دفع(?:ة|ات)", text)
    ratio = re.search(r"نسبة|بالمية|بالمائ[ةه]|٪|%", text)
    if rejected and lots and not ratio and re.search(r"عدد|كم|شحال", text):
        return "lots", None

    weight = re.search(r"وزن|طن|حمولة|كمية", text)
    controlled = re.search(r"راقب|رقاب|مراقب", text)
    if not (weight and controlled and ratio) or lots:
        return None
    if not rejected and not re.search(r"اجمالي|مجموع|كامل|كلي", text):
        return None
    kind, default = ("rejection_share", 3) if rejected else ("import_share", 2)
    precision_words = {
        "واحد": 1, "واحدة": 1, "جوج": 2, "اثنين": 2, "اثنتين": 2,
        "منزلتين": 2, "رقمين": 2, "ثلاث": 3, "ثلاثة": 3, "تلاتة": 3,
        "اربع": 4, "اربعة": 4, "خمس": 5, "خمسة": 5,
    }
    match = re.search(
        r"(\d{1,3}|واحد[ة]?|جوج|اثنين|اثنتين|ثلاث[ة]?|تلاتة|اربع[ة]?|خمس[ة]?)"
        r"\s+(?:ارقام|رقم|منازل|منزلة|خانات|خانة|عشرية|بعد الفاصلة)"
        r"|\b(منزلتين|رقمين)\s+عشري",
        text,
    )
    if not match:
        return kind, default
    value = match.group(1) or match.group(2)
    return kind, int(value) if value.isdigit() else precision_words[value]


def localized_report_answer(kind: str, language: str, value: str, formula: str = "") -> str:
    if kind == "lots":
        if language == "darija":
            return (
                "فحصيلة 2018 ما كاينش عدد الشحنات اللي ترفضات فالاستيراد. "
                f"الحصيلة كاتقول بلي ترفضو {value} طن. "
                "ما نقدرش نعرفو عدد الشحنات غير من الوزن."
            )
        return (
            "حصيلة 2018 لا تذكر عدد الشحنات المرفوضة عند الاستيراد. "
            f"تذكر رفض {value} طنًا. ولا يمكن استنتاج عدد الشحنات من الوزن وحده."
        )
    labels = {
        "import_share": (
            "نسبة الوزن المراقَب عند الاستيراد من إجمالي الوزن المراقَب في 2018",
            "فالـ2018، النسبة ديال الوزن اللي تراقب فالاستيراد من مجموع الوزن المراقب",
        ),
        "rejection_share": (
            "نسبة الوزن المرفوض من الوزن المراقَب عند الاستيراد في 2018",
            "فالـ2018، النسبة ديال الوزن اللي ترفض من الوزن المراقب فالاستيراد",
        ),
    }
    label = labels[kind][language == "darija"]
    return f"{label} هي {value}٪.\n{formula}."
