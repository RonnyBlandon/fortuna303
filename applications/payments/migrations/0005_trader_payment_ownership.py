from django.db import migrations


ADD_OWNER_FK = """
    ALTER TABLE public.payments_traderpayment
        ADD CONSTRAINT fortuna_trader_owner_fk
        FOREIGN KEY (id_management_id, id_user_id)
        REFERENCES public.vps_accountmanagement (id, id_user_id)
        NOT VALID;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0004_secure_payment_references"),
        ("vps", "0003_job_history_and_mt5_actions"),
    ]

    operations = [
        migrations.RunSQL(
            """
            ALTER TABLE public.vps_accountmanagement
                ADD CONSTRAINT fortuna_management_owner_key UNIQUE (id, id_user_id);
            """
            + ADD_OWNER_FK
            + """
            CREATE FUNCTION public.fortuna_keep_management_owner() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM public.payments_traderpayment WHERE id_management_id = OLD.id
                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '23514', CONSTRAINT = 'fortuna_management_owner_fixed',
                        MESSAGE = 'La gestión tiene obligaciones vinculadas y requiere conciliación.';
                END IF;
                RETURN NEW;
            END;
            $$;

            CREATE TRIGGER fortuna_management_owner_fixed
                BEFORE UPDATE OF id_user_id ON public.vps_accountmanagement
                FOR EACH ROW WHEN (OLD.id_user_id IS DISTINCT FROM NEW.id_user_id)
                EXECUTE FUNCTION public.fortuna_keep_management_owner();

            CREATE FUNCTION public.fortuna_keep_trader_payment() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION USING ERRCODE = '23514', CONSTRAINT = 'fortuna_trader_payment_fixed',
                        MESSAGE = 'La obligación de gestión requiere conservación y conciliación.';
                END IF;
                IF (OLD.id, OLD.id_user_id, OLD.id_management_id)
                    IS DISTINCT FROM (NEW.id, NEW.id_user_id, NEW.id_management_id) THEN
                    RAISE EXCEPTION USING ERRCODE = '23514', CONSTRAINT = 'fortuna_trader_payment_fixed',
                        MESSAGE = 'La titularidad de la obligación de gestión requiere conciliación.';
                END IF;
                RETURN NEW;
            END;
            $$;

            CREATE TRIGGER fortuna_trader_payment_fixed
                BEFORE DELETE OR UPDATE OF id, id_user_id, id_management_id ON public.payments_traderpayment
                FOR EACH ROW EXECUTE FUNCTION public.fortuna_keep_trader_payment();
            """,
            reverse_sql="""
            DROP TRIGGER fortuna_trader_payment_fixed ON public.payments_traderpayment;
            DROP TRIGGER fortuna_management_owner_fixed ON public.vps_accountmanagement;
            DROP FUNCTION public.fortuna_keep_trader_payment();
            DROP FUNCTION public.fortuna_keep_management_owner();
            ALTER TABLE public.payments_traderpayment DROP CONSTRAINT fortuna_trader_owner_fk;
            ALTER TABLE public.vps_accountmanagement DROP CONSTRAINT fortuna_management_owner_key;
            """,
        ),
    ]
