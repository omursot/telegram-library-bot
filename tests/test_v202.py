"""v202: other-food/page-splice body, definition-negation."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.answer as A

def test_other_food_secondary():
    q="حکم خوردن پنیر چیست؟"
    s="چرا که برای تذکیه شدن ماهی باید زنده از آب گرفته شود چه صیاد مسلمان باشد یا نباشد [۴]."
    assert A._secondary_sentence(q,s)

def test_cheese_ruling_stays():
    q="حکم خوردن پنیر چیست؟"
    s="خوردن پنیری که از حیوانی که گوشت آن قابل خوردن نیست تهیه شود، جایز نیست [۱]."
    assert not A._secondary_sentence(q,s)

def test_page_splice_secondary():
    q="حکم خوردن پنیر چیست؟"
    s="ایشان حلال فرمود چیزی است که خداوند حلال کرده، و مو و پنیر و 589 11- از سلمان محمدی نقل شده است [۳]."
    assert A._secondary_sentence(q,s)

def test_definition_negation_secondary():
    q="شفاعت یعنی چه؟"
    s="چراکه آیه، شفاعت را در هنگام معینی نفی می‌کند [۱]."
    assert A._secondary_sentence(q,s)

def test_definition_positive_stays():
    q="شفاعت یعنی چه؟"
    s="شفاعت در روز قیامت ثابت شده است و رسول خدا شفاعت‌کننده است [۱]."
    assert not A._secondary_sentence(q,s)
