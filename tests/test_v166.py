"""v166: semantic body/head veto, named-prayer bug, other-kafara general."""
from app.answer import (_head_direct_first, _prune_secondary,
                        _secondary_sentence)


def test_conditions_other_topic_pruned():
    q = "شرایط صحت نماز چیست؟"
    ans = ("بر اساس منابع: زیرا زوال، پایان زمان نیت روزه است و هنگام "
           "نیت باید تمام شرایط صحت روزه برقرار باشد، که از جمله آنها "
           "حضور در وطن است [۱]. شرایط صحت نماز عبارت است از طهارت از "
           "حدث و خبث، قبله، وقت، ستر عورت و نیت [۲]. نماز بدون وضو "
           "صحیح نیست و باید رو به قبله خوانده شود [۲].")
    out = _head_direct_first(q, _prune_secondary(q, ans))
    assert "شرایط صحت نماز عبارت" in out.split(".")[0]
    assert "شرایط صحت روزه" not in out


def test_named_prayer_only():
    # «نماز چیست» must not make every نماز sentence secondary
    q = "شرایط صحت نماز چیست؟"
    assert not _secondary_sentence(
        q, "شرایط صحت نماز عبارت است از طهارت و قبله و وقت و نیت.")


def test_other_kafara_general():
    q = "حکم غیبت کردن چیست و کفاره آن چیست؟"
    assert _secondary_sentence(
        q, "اول: کفاره هایی که در آن علاوه بر روزه، چیزهای دیگری هم "
           "واجب می‌شود مثل کفارۀ قتل عمد که در آن کفارۀ جمع واجب می‌شود.")
    assert not _secondary_sentence(
        q, "کفاره غیبت طلب حلالیت از صاحب غیبت و استغفار برای اوست.")


def test_network_head_never_heads():
    q = "تفسیر سوره کوثر چیست و کوثر یعنی چه؟"
    ans = ("بر اساس منابع: مستندات شبکه الکوثر درباره شارون "
           "نخست‌وزیر اسرائیل پخش شد [۱]. کوثر نهری در بهشت است و "
           "مراد از آن حضرت فاطمه و خیر کثیر است [۲]. خداوند به "
           "پیامبر کوثر عطا کرد و دشمن او ابتر است [۲].")
    out = _head_direct_first(q, _prune_secondary(q, ans))
    assert "شبکه" not in out
    assert "کوثر نهری" in out.split(".")[0]
