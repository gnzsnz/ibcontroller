package ibcontroller.agent;

import java.awt.Component;
import java.awt.Container;
import java.awt.Window;
import javax.swing.JPasswordField;
import javax.swing.JTextField;

/**
 * Credential-field boundary (Java Agent document sec 05, sec 08): {@code get_text} refuses
 * outright on any password or user name field, and {@code dump}'s tree output masks their
 * contents to {@code "<redacted password len=N>"} or {@code "<redacted user name len=N>"}.
 *
 * <p>{@code instanceof JPasswordField} is the check, not a class-name match: Gateway's password
 * field is the custom {@code twslaunch.trader.common.document.q}, a {@code JPasswordField}
 * subclass; the Gateway and TWS login frames use the same class.
 */
final class Security {

    private Security() {}

    static boolean isCredentialField(Component component) {
        return component instanceof JPasswordField;
    }

    /**
     * True for a plain {@code JTextField} in a window that also holds a password field. The rule
     * is structural, so it needs no label text and covers both login pairs (IB API and FIX),
     * showing or not. It hides every text field of such a window: too much is safe, too little
     * is a leak.
     */
    static boolean isUserNameField(Component component) {
        return component instanceof JTextField
                && !isCredentialField(component)
                && containsCredentialField(root(component));
    }

    /** The component's own window, or its topmost ancestor when it is in none. Stops at the
     * window because a dialog's parent is its owner window. */
    private static Component root(Component component) {
        Component current = component;
        while (!(current instanceof Window) && current.getParent() != null) {
            current = current.getParent();
        }
        return current;
    }

    private static boolean containsCredentialField(Component component) {
        if (isCredentialField(component)) {
            return true;
        }
        if (component instanceof Container container) {
            for (Component child : container.getComponents()) {
                if (containsCredentialField(child)) {
                    return true;
                }
            }
        }
        return false;
    }

    static String redactedPlaceholder(int length) {
        return "<redacted password len=" + length + ">";
    }

    static String redactedUserNamePlaceholder(int length) {
        return "<redacted user name len=" + length + ">";
    }
}
