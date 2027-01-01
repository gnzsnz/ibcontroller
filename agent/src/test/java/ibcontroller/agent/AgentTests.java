package ibcontroller.agent;

import java.io.IOException;
import java.io.PipedReader;
import java.io.PipedWriter;
import java.io.BufferedReader;
import java.io.PrintWriter;
import java.util.LinkedHashMap;
import java.util.Map;
import java.net.SocketAddress;
import java.net.SocketOption;
import java.nio.channels.ClosedChannelException;
import java.nio.channels.ServerSocketChannel;
import java.nio.channels.SocketChannel;
import java.nio.channels.spi.SelectorProvider;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import java.util.logging.Handler;
import java.util.logging.Level;
import java.util.logging.LogRecord;
import java.util.logging.Logger;
import java.awt.Component;
import javax.swing.JButton;
import javax.swing.JCheckBox;
import javax.swing.JComboBox;
import javax.swing.JDialog;
import javax.swing.JFrame;
import javax.swing.JList;
import javax.swing.JLabel;
import javax.swing.JPanel;
import javax.swing.JPasswordField;
import javax.swing.JTextField;
import javax.swing.JWindow;
import javax.swing.SwingUtilities;

/** Dependency-free unit tests for the agent; run with {@code make test}. */
public final class AgentTests {

    private static int failures;

    public static void main(String[] args) {
        run("parser accepts nesting up to the limit", AgentTests::parserAcceptsLimit);
        run("parser rejects deeper nesting", AgentTests::parserRejectsDeep);
        run("accept loop survives errors", AgentTests::acceptLoopSurvives);
        run("deferred click failure is logged", AgentTests::deferredClickLogged);
        run("not_found response is not a warning", AgentTests::notFoundNotWarned);
        run("DEBUG applies to agent loggers only", AgentTests::debugLevelIsAgentOnly);
        run("WARNING applies to all loggers", AgentTests::warningLevelIsGlobal);
        run("get_text with a stale window_id is window_gone", AgentTests::getTextStaleWindow);
        run("get_text without a target is bad_request", AgentTests::getTextBadRequest);
        run("activation events do not overflow", AgentTests::activationEventsDoNotOverflow);
        run("only dialogs are reported as dialogs", AgentTests::onlyDialogsAreDialogs);
        run("event stream is hello, snapshot, then newer events", AgentTests::eventStreamOrder);
        run("labelMatches ignores case and surrounding whitespace", AgentTests::labelIgnoresCase);
        run("labelMatches is a whole-label match", AgentTests::labelWholeOnly);
        run("lookup finds a button whose case differs", AgentTests::lookupCase);
        run("lookup does not match a longer button label", AgentTests::lookupNoSubstring);
        run("lookup prefers the whole label among similar buttons", AgentTests::lookupWhole);
        run("lookup finds a text field by accessible name ignoring case", AgentTests::lookupField);
        run("lookup searches nested containers", AgentTests::lookupNested);
        run("label lookup matches text ignoring case and not by substring", AgentTests::labelLookup);
        run("label lookup prefers nothing longer", AgentTests::labelLookupWhole);
        run("config dialog title ignores case", AgentTests::configTitle);
        run("select_list without an item is bad_request", AgentTests::selectListBadRequest);
        run("select_list with a stale window_id is window_gone", AgentTests::selectListStaleWindow);
        run(
                "selectItem matches ignoring case and whitespace",
                AgentTests::selectItemMatchesIgnoringCaseAndWhitespace);
        run("selectItem takes the first of equal entries", AgentTests::selectItemTakesFirstOfEqualEntries);
        run(
                "selectItem miss reports trimmed items in order",
                AgentTests::selectItemMissReportsTrimmedItemsInOrder);
        run("findFirstList takes the first in tree order", AgentTests::findFirstListTakesFirstInTreeOrder);
        run("notFoundResponse carries items", AgentTests::notFoundResponseCarriesItems);
        run("applyCheckbox sets without clicking", AgentTests::applyCheckboxSetsWithoutClicking);
        run("disabledCheckboxIsRefused", AgentTests::disabledCheckboxIsRefused);
        run("disabledOrReadOnlyTextIsRefused", AgentTests::disabledOrReadOnlyTextIsRefused);
        run("disabledListIsRefused", AgentTests::disabledListIsRefused);
        run("disabledClickWarns", AgentTests::disabledClickWarns);
        run("rowLookupFindsTheOneControl", AgentTests::rowLookupFindsTheOneControl);
        run("rowLookupMissingRowIsNotFound", AgentTests::rowLookupMissingRowIsNotFound);
        run("rowLookupAmbiguousIsAnError", AgentTests::rowLookupAmbiguousIsAnError);
        run("comboSelectsByTrimmedTextIgnoringCase", AgentTests::comboSelectsByTrimmedTextIgnoringCase);
        run("comboUnknownOptionReportsItems", AgentTests::comboUnknownOptionReportsItems);
        run("disabledComboIsRefused", AgentTests::disabledComboIsRefused);
        run("comboAlreadySelectedFiresNoAction", AgentTests::comboAlreadySelectedFiresNoAction);
        run("rowCommandsRequireStrings", AgentTests::rowCommandsRequireStrings);
        run("summarizeNamesTheRowNeverTheValue", AgentTests::summarizeNamesTheRowNeverTheValue);
        run("dump hides user names and passwords", AgentTests::dumpHidesCredentials);
        run("dump keeps text fields without a password field", AgentTests::dumpKeepsPlainText);
        run("get_text refuses user names and passwords", AgentTests::getTextRefusesCredentials);
        run("get_text reads other text fields", AgentTests::getTextReadsPlainText);
        if (failures > 0) {
            System.out.println(failures + " test(s) failed");
            System.exit(1);
        }
        System.out.println("all tests passed");
    }

    private static void run(String name, Runnable test) {
        try {
            test.run();
            System.out.println("ok   " + name);
        } catch (Throwable t) {
            failures++;
            System.out.println("FAIL " + name + ": " + t);
        }
    }

    private static void check(boolean condition, String message) {
        if (!condition) {
            throw new AssertionError(message);
        }
    }

    private static void parserAcceptsLimit() {
        Protocol.Json.parse("[".repeat(64) + "]".repeat(64));
    }

    private static void parserRejectsDeep() {
        try {
            Protocol.Json.parse("[".repeat(100_000) + "]".repeat(100_000));
        } catch (IllegalArgumentException e) {
            return;
        }
        throw new AssertionError("deep nesting was not rejected");
    }

    /** Scripted accept results: IOException, a handler that throws Error, a normal client, close. */
    private static void acceptLoopSurvives() {
        FakeServer server = new FakeServer();
        List<Integer> handled = new ArrayList<>();
        AgentMain.acceptLoop(
                server,
                client -> {
                    handled.add(handled.size());
                    if (handled.size() == 1) {
                        throw new StackOverflowError("simulated");
                    }
                });
        check(server.accepts == 4, "loop stopped early: " + server.accepts + " accepts");
        check(handled.size() == 2, "handler calls: " + handled.size());
    }

    private static void getTextStaleWindow() {
        Object response =
                Protocol.dispatch("{\"cmd\":\"get_text\",\"target\":\"x\",\"window_id\":\"nope\"}");
        check(
                response.toString().contains("error=window_gone"),
                "expected window_gone, got " + response);
    }

    private static void getTextBadRequest() {
        Object response = Protocol.dispatch("{\"cmd\":\"get_text\"}");
        check(
                response.toString().contains("error=bad_request"),
                "expected bad_request, got " + response);
    }

    private static void deferredClickLogged() {
        Logger logger = Logger.getLogger(WriteOps.class.getName());
        List<LogRecord> records = new ArrayList<>();
        Handler capture =
                new Handler() {
                    @Override
                    public void publish(LogRecord record) {
                        records.add(record);
                    }

                    @Override
                    public void flush() {}

                    @Override
                    public void close() {}
                };
        logger.addHandler(capture);
        try {
            JButton button =
                    new JButton() {
                        @Override
                        public void doClick() {
                            throw new IllegalStateException("disposed");
                        }
                    };
            WriteOps.deferClick(button, "OK");
            SwingUtilities.invokeAndWait(() -> {}); // EDT drains the deferred click first
        } catch (Exception e) {
            throw new AssertionError(e);
        } finally {
            logger.removeHandler(capture);
        }
        check(
                records.size() == 1
                        && records.get(0).getLevel() == Level.WARNING
                        && records.get(0).getMessage().contains("OK"),
                "expected one WARNING naming the target, got " + records.size());
    }

    private static List<LogRecord> serveOne(String request) throws Exception {
        Logger logger = Logger.getLogger(Protocol.class.getName());
        List<LogRecord> records = new ArrayList<>();
        Handler capture =
                new Handler() {
                    @Override
                    public void publish(LogRecord record) {
                        records.add(record);
                    }

                    @Override
                    public void flush() {}

                    @Override
                    public void close() {}
                };
        logger.addHandler(capture);
        try (ServerSocketChannel server = ServerSocketChannel.open()) {
            server.bind(new java.net.InetSocketAddress(java.net.InetAddress.getLoopbackAddress(), 0));
            try (SocketChannel client = SocketChannel.open(server.getLocalAddress())) {
                SocketChannel accepted = server.accept();
                Thread handler = new Thread(() -> Protocol.handleCommandClient(accepted));
                handler.start();
                java.io.Writer w =
                        java.nio.channels.Channels.newWriter(
                                client, java.nio.charset.StandardCharsets.UTF_8);
                w.write(request + "\n");
                w.flush();
                BufferedReader r =
                        new BufferedReader(
                                java.nio.channels.Channels.newReader(
                                        client, java.nio.charset.StandardCharsets.UTF_8));
                r.readLine();
                client.close();
                handler.join(5000);
            }
        } finally {
            logger.removeHandler(capture);
        }
        return records;
    }

    private static void notFoundNotWarned() {
        try {
            List<LogRecord> notFound =
                    serveOne("{\"cmd\":\"click\",\"target\":\"Log In\"}");
            check(
                    notFound.stream().noneMatch(r -> r.getLevel().intValue() >= Level.WARNING.intValue()),
                    "not_found must not log at WARNING, got " + notFound.size() + " records");
            List<LogRecord> bad = serveOne("{\"cmd\":\"get_text\"}");
            check(
                    bad.stream().anyMatch(r -> r.getLevel() == Level.WARNING),
                    "bad_request must still log at WARNING");
        } catch (Exception e) {
            throw new AssertionError(e);
        }
    }

    /** Runs configureLogging at a level and returns what one agent and one other logger wrote. */
    private static String logFileAt(String levelName) {
        Logger root = Logger.getLogger("");
        Logger agentParent = Logger.getLogger("ibcontroller.agent");
        Logger agent = Logger.getLogger(Protocol.class.getName());
        Logger other = Logger.getLogger("other.Library");
        Level rootLevel = root.getLevel();
        Level agentLevel = agentParent.getLevel();
        List<Handler> originalHandlers = List.of(root.getHandlers());
        try {
            Path file = Files.createTempFile("agent-log", ".log");
            try {
                originalHandlers.forEach(root::removeHandler); // keep test records off the console
                System.setProperty("ibcontroller.log.level", levelName);
                System.setProperty("ibcontroller.logfile", file.toString());
                AgentMain.configureLogging();
                agent.fine("agent-fine");
                agent.info("agent-info");
                agent.warning("agent-warning");
                other.fine("other-fine");
                other.info("other-info");
                other.warning("other-warning");
            } finally {
                System.clearProperty("ibcontroller.log.level");
                System.clearProperty("ibcontroller.logfile");
                for (Handler handler : root.getHandlers()) {
                    root.removeHandler(handler);
                    handler.close();
                }
                originalHandlers.forEach(root::addHandler);
                root.setLevel(rootLevel);
                agentParent.setLevel(agentLevel);
            }
            String written = Files.readString(file);
            Files.delete(file);
            return written;
        } catch (Exception e) {
            throw new AssertionError(e);
        }
    }

    private static void debugLevelIsAgentOnly() {
        String log = logFileAt("DEBUG");
        check(log.contains("agent-fine"), "agent FINE must be written at DEBUG");
        check(!log.contains("other-fine"), "non-agent FINE must not be written at DEBUG");
        check(log.contains("other-info"), "non-agent INFO must be written at DEBUG");
    }

    private static void warningLevelIsGlobal() {
        String log = logFileAt("WARNING");
        check(!log.contains("agent-info"), "agent INFO must not be written at WARNING");
        check(!log.contains("other-info"), "non-agent INFO must not be written at WARNING");
        check(log.contains("agent-warning"), "agent WARNING must be written at WARNING");
        check(log.contains("other-warning"), "non-agent WARNING must be written at WARNING");
    }

    /** Scripted server: accept 1 throws IOException, 2-3 return clients, 4 closes itself. */
    private static final class FakeServer extends ServerSocketChannel {
        int accepts;

        FakeServer() {
            super(SelectorProvider.provider());
        }

        @Override
        public SocketChannel accept() throws IOException {
            accepts++;
            switch (accepts) {
                case 1 -> throw new IOException("simulated accept failure");
                case 2, 3 -> {
                    return SocketChannel.open();
                }
                default -> {
                    close();
                    throw new ClosedChannelException();
                }
            }
        }

        @Override
        public ServerSocketChannel bind(SocketAddress local, int backlog) {
            return this;
        }

        @Override
        public <T> ServerSocketChannel setOption(SocketOption<T> name, T value) {
            return this;
        }

        @Override
        public <T> T getOption(SocketOption<T> name) {
            return null;
        }

        @Override
        public Set<SocketOption<?>> supportedOptions() {
            return Set.of();
        }

        @Override
        public java.net.ServerSocket socket() {
            throw new UnsupportedOperationException();
        }

        @Override
        public SocketAddress getLocalAddress() {
            return null;
        }

        @Override
        protected void implCloseSelectableChannel() {}

        @Override
        protected void implConfigureBlocking(boolean block) {}
    }

    @SuppressWarnings("unchecked")
    private static <T> T bridgeField(String name) {
        try {
            java.lang.reflect.Field field = EventBridge.class.getDeclaredField(name);
            field.setAccessible(true);
            return (T) field.get(null);
        } catch (ReflectiveOperationException e) {
            throw new AssertionError(e);
        }
    }

    /** A full queue drops an observation event silently: no overflow flag, no seq gap, no registry change. */
    private static void activationEventsDoNotOverflow() {
        java.util.concurrent.BlockingQueue<Map<String, Object>> queue = bridgeField("queue");
        java.util.concurrent.atomic.AtomicBoolean overflowed = bridgeField("overflowed");
        java.util.concurrent.atomic.AtomicLong seq = bridgeField("seq");
        Map<String, ?> registry = bridgeField("windowsById");
        int registered = registry.size();
        queue.clear();
        overflowed.set(false);
        while (queue.remainingCapacity() > 0) {
            EventBridge.enqueueEvent("window_opened", window("w1"));
        }
        long seqBefore = seq.get();
        EventBridge.enqueueObservation("window_activated", window("w1"));
        check(!overflowed.get(), "observation set the overflow flag");
        check(seq.get() == seqBefore, "dropped observation consumed a seq");
        check(registry.size() == registered, "observation changed the registry");
        queue.clear();
        Map<String, Object> info = window("w1");
        info.put("visible", true);
        EventBridge.enqueueObservation("window_activated", info);
        Map<String, Object> message = queue.poll();
        check(message != null, "observation not queued");
        check("window_activated".equals(message.get("kind")), "kind: " + message);
        check(((Map<?, ?>) message.get("window")).containsKey("visible"), "no visible: " + message);
        check(!overflowed.get(), "queued observation set the overflow flag");
        queue.clear();
    }

    private static void onlyDialogsAreDialogs() {
        check(EventBridge.isDialog(JDialog.class), "JDialog");
        check(!EventBridge.isDialog(JFrame.class), "JFrame");
        check(!EventBridge.isDialog(JWindow.class), "JWindow");
    }

    /** Events queued before a client attaches are superseded by its snapshot; later ones follow it. */
    private static void eventStreamOrder() {
        try {
            EventBridge.startWriter();
            EventBridge.enqueueEvent("window_opened", window("w1")); // before any client
            PipedWriter pipe = new PipedWriter();
            BufferedReader in = new BufferedReader(new PipedReader(pipe));
            PrintWriter out = new PrintWriter(pipe, true);
            EventBridge.attachClient(out, () -> List.of(window("w1")));
            EventBridge.enqueueEvent("window_closed", window("w1"));
            List<String> types = new ArrayList<>();
            List<String> kinds = new ArrayList<>();
            while (kinds.isEmpty() || !kinds.get(kinds.size() - 1).equals("window_closed")) {
                String line = in.readLine();
                check(line != null, "stream ended early: " + types);
                @SuppressWarnings("unchecked")
                Map<String, Object> message = (Map<String, Object>) Protocol.Json.parse(line);
                types.add((String) message.get("type"));
                if (message.get("kind") != null) {
                    kinds.add((String) message.get("kind"));
                }
            }
            check(types.get(0).equals("hello"), "first message: " + types);
            int snapshot = types.indexOf("snapshot");
            check(snapshot == 1, "snapshot not right after hello: " + types);
            check(!types.subList(0, snapshot).contains("event"), "event before snapshot: " + types);
            check(kinds.equals(List.of("window_closed")), "stale event survived: " + kinds);
        } catch (IOException e) {
            throw new AssertionError(e);
        }
    }

    private static Map<String, Object> window(String id) {
        Map<String, Object> info = new LinkedHashMap<>();
        info.put("class", "test.Window");
        info.put("window_id", id);
        return info;
    }

    private static void labelIgnoresCase() {
        check(ComponentLookup.labelMatches("Log In", "log in"), "case");
        check(ComponentLookup.labelMatches("OK", " ok "), "whitespace");
        check(!ComponentLookup.labelMatches(null, "x"), "null target");
        check(!ComponentLookup.labelMatches("x", null), "null actual");
    }

    private static void labelWholeOnly() {
        check(!ComponentLookup.labelMatches("Log In", "Paper Log In"), "suffix");
        check(!ComponentLookup.labelMatches("No", "Not now"), "prefix");
        check(!ComponentLookup.labelMatches("OK", "Book"), "inner");
    }

    private static void lookupCase() {
        JPanel panel = new JPanel();
        JButton button = new JButton("Log In");
        panel.add(button);
        List<Component> found = ComponentLookup.matchesByAccessibleName(panel, "log in");
        check(found.size() == 1 && found.get(0) == button, "button not found");
    }

    private static void lookupNoSubstring() {
        JPanel panel = new JPanel();
        panel.add(new JButton("Paper Log In"));
        check(ComponentLookup.matchesByAccessibleName(panel, "Log In").isEmpty(), "substring matched");
    }

    private static void lookupWhole() {
        JPanel panel = new JPanel();
        panel.add(new JButton("Paper Log In"));
        JButton exact = new JButton("Log In");
        panel.add(exact);
        List<Component> found = ComponentLookup.matchesByAccessibleName(panel, "LOG IN");
        check(found.size() == 1 && found.get(0) == exact, "wrong match");
    }

    private static void lookupField() {
        JPanel panel = new JPanel();
        JTextField field = new JTextField();
        field.getAccessibleContext().setAccessibleName("Password");
        panel.add(field);
        List<Component> found = ComponentLookup.matchesByAccessibleName(panel, "password");
        check(found.size() == 1 && found.get(0) == field, "field not found");
    }

    /** Login form with two user name/password pairs in separate containers, one hidden. */
    private static List<JTextField> loginFields() {
        JPanel root = new JPanel();
        List<JTextField> fields = new ArrayList<>();
        for (boolean visible : new boolean[] {true, false}) {
            JPanel pair = new JPanel();
            pair.setVisible(visible);
            for (JTextField field :
                    List.of(new JTextField("jsmith"), new JPasswordField("hunter2"))) {
                JPanel row = new JPanel();
                row.add(field);
                pair.add(row);
                fields.add(field);
            }
            root.add(pair);
        }
        return fields;
    }

    private static void dumpHidesCredentials() {
        for (JTextField field : loginFields()) {
            boolean password = field instanceof JPasswordField;
            Map<String, Object> entry = ComponentLookup.describe(field, field.getParent());
            String expected =
                    password ? "<redacted password len=7>" : "<redacted user name len=6>";
            check(expected.equals(entry.get("text")), "text: " + entry.get("text"));
            check(
                    entry.get("credential_field").equals(password),
                    "credential_field must mark password fields only");
        }
    }

    private static void dumpKeepsPlainText() {
        JPanel panel = new JPanel();
        JTextField field = new JTextField("4001");
        panel.add(field);
        check("4001".equals(ComponentLookup.describe(field, panel).get("text")), "text hidden");
    }

    private static void getTextRefusesCredentials() {
        for (JTextField field : loginFields()) {
            try {
                ComponentLookup.readText(field, "x");
            } catch (ComponentLookup.CredentialRefusedException e) {
                continue;
            }
            throw new AssertionError("not refused: " + field.getClass().getName());
        }
    }

    private static void getTextReadsPlainText() {
        check("4001".equals(ComponentLookup.readText(new JTextField("4001"), "x")), "wrong text");
    }

    private static void lookupNested() {
        JPanel panel = new JPanel();
        JPanel child = new JPanel();
        JButton button = new JButton("Log In");
        child.add(button);
        panel.add(child);
        List<Component> found = ComponentLookup.matchesByAccessibleName(panel, "LOG in");
        check(found.size() == 1 && found.get(0) == button, "nested not found");
    }

    private static void labelLookup() {
        JPanel panel = new JPanel();
        JLabel label = new JLabel("Socket port");
        panel.add(label);
        check(WriteOps.findLabelByTextIn(panel, "SOCKET PORT") == label, "label not found");
        check(WriteOps.findLabelByTextIn(panel, "Socket") == null, "substring matched");
    }

    private static void labelLookupWhole() {
        JPanel panel = new JPanel();
        panel.add(new JLabel("Socket port (read-only)"));
        JLabel exact = new JLabel("Socket port");
        panel.add(exact);
        check(WriteOps.findLabelByTextIn(panel, "socket port") == exact, "wrong label");
    }

    private static JList<String> listOf(String... entries) {
        return new JList<>(entries);
    }

    private static void selectListBadRequest() {
        Object response = Protocol.dispatch("{\"cmd\":\"select_list\",\"window_id\":\"x\"}");
        check(
                response.toString().contains("error=bad_request"),
                "expected bad_request, got " + response);
    }

    private static void selectListStaleWindow() {
        Object response =
                Protocol.dispatch(
                        "{\"cmd\":\"select_list\",\"item\":\"a\",\"window_id\":\"nope\"}");
        check(
                response.toString().contains("error=window_gone"),
                "expected window_gone, got " + response);
    }

    private static void selectItemMatchesIgnoringCaseAndWhitespace() {
        JList<String> list = listOf("Phone 1", " Phone 2 ");
        int index = WriteOps.selectItem(list, "phone 2");
        check(index == 1, "index " + index);
        check(list.getSelectedIndex() == 1, "selected " + list.getSelectedIndex());
    }

    private static void selectItemTakesFirstOfEqualEntries() {
        JList<String> list = listOf("Phone", "Other", " phone ");
        check(WriteOps.selectItem(list, "PHONE") == 0, "not the lower index");
    }

    private static void selectItemMissReportsTrimmedItemsInOrder() {
        JList<String> list = listOf("Phone 1", " Phone 2 ");
        try {
            WriteOps.selectItem(list, "nope");
            check(false, "expected ListNotFoundException");
        } catch (ComponentLookup.ListNotFoundException e) {
            check(
                    e.items.equals(List.of("Phone 1", "Phone 2")),
                    "items " + e.items);
        }
        check(list.getSelectedIndex() == -1, "selection changed");
        try {
            WriteOps.selectItem(listOf(), "nope");
            check(false, "expected ListNotFoundException");
        } catch (ComponentLookup.ListNotFoundException e) {
            check(e.items != null && e.items.isEmpty(), "items " + e.items);
        }
    }

    private static void findFirstListTakesFirstInTreeOrder() {
        JPanel root = new JPanel();
        JPanel nested = new JPanel();
        JList<String> a = listOf("a");
        JList<String> b = listOf("b");
        nested.add(a);
        root.add(nested);
        root.add(b);
        check(WriteOps.findFirstList(root) == a, "not list A");
        check(WriteOps.findFirstList(new JPanel()) == null, "expected null");
    }

    private static void notFoundResponseCarriesItems() {
        Map<String, Object> with =
                Protocol.notFoundResponse(
                        new ComponentLookup.ListNotFoundException(
                                "x", List.of("Phone 1", "Phone 2")));
        check("not_found".equals(with.get("error")), "error " + with);
        check(
                Protocol.Json.write(with).contains("\"items\":[\"Phone 1\",\"Phone 2\"]"),
                "json " + Protocol.Json.write(with));
        Map<String, Object> without =
                Protocol.notFoundResponse(new ComponentLookup.ListNotFoundException("x", null));
        check(!without.containsKey("items"), "items present " + without);
    }

    private static void applyCheckboxSetsWithoutClicking() {
        JCheckBox box = new JCheckBox();
        int[] items = new int[1];
        int[] actions = new int[1];
        box.addItemListener(e -> items[0]++);
        box.addActionListener(e -> actions[0]++);
        WriteOps.applyCheckbox(box, true, "box");
        check(box.isSelected(), "not selected");
        check(items[0] == 1 && actions[0] == 0, "items " + items[0] + " actions " + actions[0]);
        WriteOps.applyCheckbox(box, true, "box");
        check(items[0] == 1, "changed again");
        WriteOps.applyCheckbox(box, false, "box");
        check(!box.isSelected(), "still selected");
    }

    private static void checkDisabled(Runnable write) {
        try {
            write.run();
            check(false, "expected ElementDisabledException");
        } catch (ComponentLookup.ElementDisabledException e) {
            // refused
        }
    }

    private static void disabledCheckboxIsRefused() {
        JCheckBox box = new JCheckBox();
        box.setEnabled(false);
        checkDisabled(() -> WriteOps.applyCheckbox(box, true, "box"));
        check(!box.isSelected(), "state changed");
        checkDisabled(() -> WriteOps.applyCheckbox(box, false, "box"));
    }

    private static void disabledOrReadOnlyTextIsRefused() {
        JTextField disabled = new JTextField("old");
        disabled.setEnabled(false);
        checkDisabled(() -> WriteOps.applyText(disabled, "new", "field"));
        check(disabled.getText().equals("old"), "disabled text changed");
        JTextField readOnly = new JTextField("old");
        readOnly.setEditable(false);
        checkDisabled(() -> WriteOps.applyText(readOnly, "new", "field"));
        check(readOnly.getText().equals("old"), "read-only text changed");
    }

    private static void disabledListIsRefused() {
        JList<String> list = listOf("Phone 1", "Phone 2");
        list.setEnabled(false);
        checkDisabled(() -> WriteOps.selectItem(list, "Phone 2"));
        checkDisabled(() -> WriteOps.selectItem(list, "nope"));
        check(list.getSelectedIndex() == -1, "selection changed");
    }

    private static void disabledClickWarns() {
        Logger logger = Logger.getLogger(WriteOps.class.getName());
        List<LogRecord> records = new ArrayList<>();
        Handler capture =
                new Handler() {
                    @Override
                    public void publish(LogRecord record) {
                        records.add(record);
                    }

                    @Override
                    public void flush() {}

                    @Override
                    public void close() {}
                };
        logger.addHandler(capture);
        try {
            JButton button = new JButton();
            WriteOps.warnIfDisabled(button, "OK");
            check(records.isEmpty(), "enabled button logged");
            button.setEnabled(false);
            WriteOps.warnIfDisabled(button, "OK");
            check(
                    records.size() == 1 && records.get(0).getLevel() == Level.WARNING,
                    "expected one WARNING, got " + records.size());
        } finally {
            logger.removeHandler(capture);
        }
    }

    private static JPanel rowOf(String name, Component... controls) {
        JPanel row = new JPanel();
        row.setName(name);
        for (Component control : controls) {
            row.add(control);
        }
        return row;
    }

    private static <T extends Component> T inRow(JPanel root, String row, Class<T> type) {
        return ComponentLookup.findInRow(List.of(root), row, type, "controls");
    }

    private static void rowLookupFindsTheOneControl() {
        JPanel root = new JPanel();
        JTextField field = new JTextField();
        JComboBox<String> combo = new JComboBox<>(new String[] {"a"});
        combo.setEditable(true);
        JTextField beside = new JTextField();
        root.add(rowOf("Socket port", field));
        root.add(rowOf("Logging Level", combo, beside));
        check(inRow(root, "SOCKET PORT", JTextField.class) == field, "field not found");
        check(inRow(root, "logging level", JComboBox.class) == combo, "drop-down not found");
        check(inRow(root, "Logging Level", JTextField.class) == beside, "editor counted");
    }

    private static void rowLookupMissingRowIsNotFound() {
        JPanel root = new JPanel();
        root.add(rowOf("Socket port", new JTextField()));
        try {
            inRow(root, "Socket", JTextField.class);
            check(false, "expected ElementNotFoundException");
        } catch (ComponentLookup.ElementNotFoundException e) {
            check("no row named Socket".equals(e.getMessage()), e.getMessage());
        }
    }

    private static void rowLookupAmbiguousIsAnError() {
        JPanel root = new JPanel();
        root.add(rowOf("Twice", new JTextField()));
        root.add(rowOf("Twice", new JTextField()));
        root.add(rowOf("Empty"));
        root.add(rowOf("Two", new JTextField(), new JTextField()));
        Map<String, String> expected =
                Map.of(
                        "Twice", "row Twice matches 2 components",
                        "Empty", "row Empty holds 0 controls",
                        "Two", "row Two holds 2 controls");
        expected.forEach(
                (row, message) -> {
                    try {
                        inRow(root, row, JTextField.class);
                        check(false, "expected IllegalStateException for " + row);
                    } catch (IllegalStateException e) {
                        check(message.equals(e.getMessage()), e.getMessage());
                    }
                });
    }

    private static void comboSelectsByTrimmedTextIgnoringCase() {
        JComboBox<String> words = new JComboBox<>(new String[] {"System", " Error "});
        WriteOps.selectOption(words, "error", "row");
        check(words.getSelectedIndex() == 1, "selected " + words.getSelectedIndex());
        JComboBox<Integer> numbers = new JComboBox<>(new Integer[] {1, 4});
        WriteOps.selectOption(numbers, " 4 ", "row");
        check(numbers.getSelectedIndex() == 1, "selected " + numbers.getSelectedIndex());
    }

    private static void comboUnknownOptionReportsItems() {
        JComboBox<String> combo = new JComboBox<>(new String[] {"System", " Error "});
        try {
            WriteOps.selectOption(combo, "Nothing", "row");
            check(false, "expected ListNotFoundException");
        } catch (ComponentLookup.ListNotFoundException e) {
            check(e.items.equals(List.of("System", "Error")), "items " + e.items);
        }
        check(combo.getSelectedIndex() == 0, "selection changed");
    }

    private static void disabledComboIsRefused() {
        JComboBox<String> combo = new JComboBox<>(new String[] {"a", "b"});
        combo.setEnabled(false);
        checkDisabled(() -> WriteOps.selectOption(combo, "b", "row"));
        check(combo.getSelectedIndex() == 0, "selection changed");
    }

    private static void comboAlreadySelectedFiresNoAction() {
        JComboBox<String> combo = new JComboBox<>(new String[] {"a", "b"});
        int[] actions = new int[1];
        combo.addActionListener(e -> actions[0]++);
        WriteOps.selectOption(combo, "a", "row");
        check(actions[0] == 0, "actions " + actions[0]);
        WriteOps.selectOption(combo, "b", "row");
        check(actions[0] == 1, "actions " + actions[0]);
    }

    private static void rowCommandsRequireStrings() {
        for (String request :
                List.of(
                        "{\"cmd\":\"set_text_in_row\",\"row\":\"r\"}",
                        "{\"cmd\":\"set_text_in_row\",\"value\":\"v\"}",
                        "{\"cmd\":\"select_in_row\",\"row\":\"r\",\"item\":1}",
                        "{\"cmd\":\"select_in_row\",\"item\":\"i\"}")) {
            Object response = Protocol.dispatch(request);
            check(
                    response.toString().contains("error=bad_request"),
                    "expected bad_request, got " + response);
        }
    }

    private static void summarizeNamesTheRowNeverTheValue() {
        String summary =
                Protocol.summarize(
                        "{\"cmd\":\"set_text_in_row\",\"row\":\"Socket port\","
                                + "\"value\":\"s3cret\",\"window_id\":\"w1\"}");
        check("set_text_in_row row=Socket port".equals(summary), summary);
    }

    private static void configTitle() {
        check(WriteOps.isConfigDialogTitle("Global Configuration"), "title case");
        check(WriteOps.isConfigDialogTitle("global configuration"), "lower");
        check(WriteOps.isConfigDialogTitle("Configuration"), "bare");
        check(!WriteOps.isConfigDialogTitle("Settings"), "settings");
        check(!WriteOps.isConfigDialogTitle(null), "null");
    }
}
